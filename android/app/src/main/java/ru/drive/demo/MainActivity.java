package ru.drive.demo;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.Dialog;
import android.content.SharedPreferences;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.media.AudioAttributes;
import android.media.MediaPlayer;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.provider.Settings;
import android.text.InputType;
import android.text.SpannableString;
import android.text.Spanned;
import android.text.style.ForegroundColorSpan;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.HapticFeedbackConstants;
import android.view.View;
import android.view.ViewGroup;
import android.view.ViewTreeObserver;
import android.view.Window;
import android.view.WindowManager;
import android.view.accessibility.AccessibilityNodeInfo;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;
import org.json.JSONArray;
import org.json.JSONObject;
import java.io.File;
import java.io.FileOutputStream;
import java.math.BigDecimal;
import java.math.RoundingMode;
import java.time.LocalDateTime;
import java.time.format.DateTimeFormatter;
import java.util.Locale;
import java.util.concurrent.Callable;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Native driver-facing demonstration. Data and predictions always come from the paired server. */
public final class MainActivity extends Activity {
    private static final int BG = Color.rgb(56,61,73), CARD = Color.rgb(37,41,48), SURFACE = Color.rgb(69,76,88);
    private static final int TEXT = Color.rgb(246,248,250), MUTED = Color.rgb(174,182,193), CYAN = Color.rgb(40,182,237);
    private static final int LIME = Color.rgb(173,226,94), ROSE = Color.rgb(241,108,133);
    private static final int ORDER_CARD = Color.rgb(70,80,94), ORDER_DOTS = Color.rgb(104,122,137);
    private static final int ORDER_FARE = Color.rgb(180,236,89), ORDER_STARS = Color.rgb(255,218,74);
    private static final int FREE_SWITCH = Color.rgb(156,235,39), BUSY_SWITCH = Color.rgb(241,103,119);
    private static final int ORDER_AI = Color.rgb(64,190,246);
    private final Handler handler = new Handler(Looper.getMainLooper());
    private final ExecutorService executor = Executors.newFixedThreadPool(3);
    private final ExecutorService actionExecutor = Executors.newFixedThreadPool(2);
    private SharedPreferences preferences;
    private ApiClient api, connectionClient, orderDialogClient;
    private FrameLayout root, bodyFrame, drawer;
    private LinearLayout screen, header, content, bottom;
    private ScrollView contentScroll;
    private TextView demoStatus;
    private TextView microphoneStatus, voicePanelStatus, voiceTranscript, voiceToggle;
    private VoiceIndicator mainVoiceIndicator, sheetVoiceIndicator;
    private final TripScreenState tripScreenState = new TripScreenState();
    private ActiveTripView activeTripView;
    private JSONObject pendingTripOrder;
    private TripTrace pendingTripTrace;
    private boolean tripRefreshing;
    private boolean detailQueued;
    private JSONObject session = new JSONObject(), income = new JSONObject();
    private JSONArray orders = new JSONArray();
    private String ordersSimulatedAt = "";
    private Dialog currentSheet, connectionDialog, orderDialog, orderDetailsDialog;
    private Runnable sheetAutoClose;
    private String detailOrderId = "", detailRunId = "", orderDialogRunId = "", mapError = "";
    private LinearLayout detailContent, detailActions;
    private ScrollView detailScroll;
    private OrderMapView detailMap;
    private JSONObject mapLayout;
    private ApiClient mapClient;
    private boolean mapLoading;
    private MediaPlayer player;
    private MediaPlayer smartPreparedAudio;
    private File audioFile;
    private VoiceController voice;
    private RecordedSpeech recordedSpeech;
    private String recordedSnapshot = "", recordedReplyId = "";
    private JSONArray recordedNotifications = new JSONArray();
    private String detailRecordedNotification = "";
    private String smartHeardText = "";
    private Runnable queuedDetailsClose;
    private final RecordedSessionGate recordedSessionGate = new RecordedSessionGate();
    private JSONObject recordedActiveOrder;
    private String recordedResultUtterance = "";
    private Dialog recordedResultSheet;
    private long recordedResultCloseDelay;
    private double recordedReplyDeadline;
    private boolean recordedPolling, recordedCommandPending;
    private volatile boolean visible;
    private boolean refreshing, connected, polling;
    private boolean notificationsUpdating, tripSkipping, zoneUpdating, orderSubmitting;
    private int renderedTab = -1;
    private boolean voiceEnabled, voiceBusy, audioPending, permissionPrompted, listeningForQuestion;
    private int voiceFailures, audioGeneration;
    private long voiceRetryNotBefore;
    private ApiClient voiceFailureClient;
    private long voiceAcknowledgedUntil;
    private String voiceState = "Голосовой помощник выключен", heardText = "";
    private static final String MICROPHONE_BLOCKED = "Android отключил запись. Освободите микрофон или завершите звонок.";
    private static final int MICROPHONE_PERMISSION = 42;
    private volatile int generation = 0;
    private volatile int stateRevision;
    private int tab = 0;
    private long lastNotification = 0;
    private String errorText = "", selectedOrder = "";
    private UiVoiceContext voiceUiContext;
    private boolean voiceUiPending;
    private JSONArray sheetVoiceOrders;
    private String sheetVoiceAdviceViewId = "";
    private String sheetVoiceOrderId = "";
    private JSONObject sheetVoiceSelectedOrder;
    private String voiceActionFeedback = "";
    private Dialog smartDialog, smartPriceDialog;
    private JSONObject smartOffer, queuedOrder;
    private SmartVoiceView smartVoicePanel;
    private OrderMapView smartMap;
    private TextView smartMapStatus;
    private SmartTimer smartTimer;
    private LinearLayout smartActions;
    private long smartDeadline;
    private static final long SMART_OFFER_MILLIS = 30000;
    private boolean smartPolling, smartSubmitting;
    private static final Locale RU = new Locale("ru", "RU");

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        preferences = getSharedPreferences("driver_demo_connection", MODE_PRIVATE);
        voiceEnabled = preferences.getBoolean("voice_enabled", true);
        voice = new VoiceController(this, handler, new VoiceController.Listener() {
            @Override public void onState(String state, String heard, boolean wakeDetected) {
                if (recordedSessionFinished()) return;
                if (smartDialog != null && !canShowSmartOffer(smartOffer)) { closeSmartOffer(); return; }
                boolean passiveRecordedReply = isRecorded() && smartDialog != null
                        && RecordedReplyBinding.passiveListening(voice.isReplyFor(recordedPopupReplyContext()), state, heard, smartHeardText);
                if (isRecorded() && recordedSpeech != null && !recordedSpeech.busy())
                    recordedSpeech.setAllowed(!recordedCommandPending && (passiveRecordedReply
                            || !state.equals("listening") && !state.equals("processing") && !state.equals("checking_wake")));
                // Recognition is paused for narration and recommendation requests.
                // A late transport callback must not replace their actual status.
                if (smartDialog != null && isSmartNarrating()) { showSmartNarrating(); return; }
                if (smartDialog == null && (voiceBusy || audioPending || player != null)) return;
                if (state.equals("microphone_recovered")) {
                    voiceFailures = 0; voiceRetryNotBefore = 0;
                    handler.removeCallbacks(voiceRetry);
                }
                if (state.equals("microphone_blocked") || voice.isMicrophoneBlocked()) {
                    if (!voiceUiPending) voiceUiContext = null;
                    listeningForQuestion = false; heardText = ""; voiceAcknowledgedUntil = 0;
                    handler.removeCallbacks(voiceAckReset);
                    voiceState = MICROPHONE_BLOCKED;
                    if (smartDialog != null) {
                        tryStartSmartSpeech();
                        if (!smartSubmitting && smartPriceDialog == null)
                            setSmartVoiceState("Микрофон недоступен", "Освободите микрофон. Пока доступны кнопки.", false);
                    }
                    updateVoiceViews();
                    return;
                }
                if (state.equals("transport_recovered")) { voiceFailures = 0; voiceRetryNotBefore = 0; return; }
                if (!voiceUiPending && (state.equals("waiting_wake") || state.equals("timeout") || state.equals("no_speech") || state.equals("clarify"))) voiceUiContext = null;
                boolean delayed = state.equals("transport_delayed") || state.equals("session_delayed")
                        || state.equals("response_delayed") || state.equals("server_delayed");
                if (smartDialog != null) {
                    if (!heard.isEmpty()) smartHeardText = heard;
                    if (state.equals("waiting_wake") || state.equals("timeout") || state.equals("clarify") || state.equals("no_speech")) smartHeardText = "";
                    if (isRecorded() && !passiveRecordedReply && voiceUiContext == null && (state.equals("listening") || state.equals("processing") || state.equals("checking_wake")))
                        voiceUiContext = captureVoiceUiContext();
                    tryStartSmartSpeech();
                    if (!smartSubmitting && smartPriceDialog == null) {
                        if (state.equals("connecting") && !voice.isMicrophoneReady()) setSmartVoiceState("Готовим голосовой канал", "Можно выбрать действие кнопкой", false);
                        else if (state.equals("session_delayed")) setSmartVoiceState("Подключаем распознавание", "Подключение занимает больше времени…", false);
                        else if (state.equals("response_delayed")) setSmartVoiceState("Ожидаем ответ", "Ответ задерживается. Можно выбрать действие кнопкой", false);
                        else if (state.equals("server_delayed")) setSmartVoiceState("Сервер обрабатывает голос", "Обработка задерживается…", false);
                        else if (state.equals("transport_delayed")) setSmartVoiceState("Передаём голос", "Передача задерживается…", false);
                        else if (state.equals("processing")) setSmartVoiceState("Распознаю ответ", "Проверяю фразу и сумму", false);
                        else if (state.equals("checking_wake")) setSmartVoiceState("Проверяю обращение", "Можно продолжать говорить", false);
                        else if (state.equals("no_speech")) setSmartVoiceState("Не расслышал", "Повторите ответ или выберите кнопку", false);
                        else if (state.equals("clarify")) setSmartVoiceState("Слушаю вас", "Скажите «Бери», «Ставь 200» или «Пропустить»", true);
                        else if (isRecorded() && state.equals("waiting_wake")) showSmartListeningReady();
                        else setSmartVoiceState("Слушаю вас", smartHeardText.isEmpty()
                                ? "Произнесите запрос"
                                : "Вы говорите: «" + smartHeardText + "»", voice.isMicrophoneReady());
                    }
                    return;
                }
                boolean wasListening = listeningForQuestion;
                boolean wasCheckingWake = "Проверяю обращение…".equals(voiceState);
                if (!delayed) listeningForQuestion = state.equals("listening");
                if (listeningForQuestion && !wasListening) heardText = "";
                voiceState = state.equals("connecting") ? "Подключаем микрофон к серверу…"
                        : state.equals("session_delayed") ? "Подключение распознавания занимает больше времени…"
                        : state.equals("response_delayed") ? "Ожидаем ответ сервера…"
                        : state.equals("server_delayed") ? "Обработка голоса на сервере задерживается…"
                        : state.equals("transport_delayed") ? "Передача голоса задерживается…"
                        : state.equals("processing") ? "Распознаю запрос…"
                        : state.equals("checking_wake") ? "Проверяю обращение…"
                        : state.equals("no_speech") ? "Не расслышал. Повторите запрос."
                        : state.equals("listening") ? "Слушаю вопрос…"
                        : state.equals("timeout") ? "Не услышал вопрос. Скажите «Эй, драйви» ещё раз" : "Скажите «Эй, драйви»";
                // Incidental speech before the wake phrase is not presented as a user's question.
                if (state.equals("listening") && !heard.isEmpty()) heardText = heard;
                updateVoiceViews();
                boolean newVoiceContext = voiceUiContext == null;
                if ((listeningForQuestion || state.equals("checking_wake") || isRecorded() && state.equals("processing")) && newVoiceContext) {
                    voiceUiContext = captureVoiceUiContext();
                }
                if (listeningForQuestion && !wasListening && (newVoiceContext || wasCheckingWake)) {
                    View indicator = sheetVoiceIndicator != null ? sheetVoiceIndicator : mainVoiceIndicator;
                    if (indicator != null) {
                        indicator.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);
                        indicator.announceForAccessibility("Драйви активирован. Слушаю ваш вопрос.");
                    }
                }
            }
            @Override public void onCommand(String command) { onCommand(command, new JSONObject()); }
            @Override public void onCommand(String command, JSONObject response) {
                if (smartDialog != null && !canShowSmartOffer(smartOffer)) { closeSmartOffer(); return; }
                if (isRecorded()) { submitRecordedCommand(command, "voice", response.optString("speech_event_id"), null); return; }
                if (smartDialog != null) {
                    if (!isSmartNarrating() && smartPriceDialog == null) submitSmartReply(obj("text", command));
                    return;
                }
                if (voiceBusy || audioPending || player != null) return;
                boolean wasListening = listeningForQuestion;
                listeningForQuestion = false;
                voiceFailures = 0;
                voiceRetryNotBefore = 0;
                heardText = command;
                voiceState = "Запрос распознан. Рассчитываем ответ…";
                voiceAcknowledgedUntil = SystemClock.uptimeMillis() + 1800;
                handler.removeCallbacks(voiceAckReset); handler.postDelayed(voiceAckReset, 1800);
                updateVoiceViews();
                View indicator = sheetVoiceIndicator != null ? sheetVoiceIndicator : mainVoiceIndicator;
                if (indicator != null) {
                    // A complete wake phrase + question can arrive without a listening-state callback.
                    if (!wasListening) indicator.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);
                    indicator.announceForAccessibility("Запрос принят. Рассчитываю ответ.");
                }
                executeVoiceUiCommand(command);
            }
            @Override public void onError(Exception error) {
                if (smartDialog != null && isSmartNarrating()) { showSmartNarrating(); return; }
                if (smartDialog == null && (voiceBusy || audioPending || player != null)) return;
                if (isRecorded() && smartDialog == null && error instanceof PcmTransport.ExpiredException) {
                    // A feed's short answer window ended normally. Retire its
                    // selection immediately, without a network-error retry pause.
                    recordedReplyId = ""; recordedReplyDeadline = 0; voiceUiContext = null;
                    listeningForQuestion = false; heardText = "";
                    voiceFailures = 0; voiceRetryNotBefore = 0;
                    voiceState = "Скажите «Эй, драйви»"; updateVoiceViews();
                    recordedSpeech.setAllowed(!recordedCommandPending && orderDialog == null && smartPriceDialog == null);
                    ensureVoiceStarted(false); return;
                }
                int status = error instanceof ApiClient.ApiException ? ((ApiClient.ApiException)error).status : 0;
                if (isRecorded() && status == 409) {
                    // Recorded offers can disappear between the last poll and ASR setup.
                    // Expiry closes that reply window, not the driver's entire voice channel.
                    recordedReplyId = ""; recordedReplyDeadline = 0; voiceUiContext = null;
                    voiceFailures = 0; voiceRetryNotBefore = 0; listeningForQuestion = false;
                    voiceState = "Предложение изменилось. Скажите «Эй, драйви»"; updateVoiceViews();
                    refreshFull(); handler.postDelayed(() -> ensureVoiceStarted(false), 350); return;
                }
                String failure = error instanceof java.net.SocketException || error instanceof java.net.SocketTimeoutException
                        || error instanceof java.net.UnknownHostException || status == 502 || status == 504
                        ? "Соединение прервалось. Повторите запрос." : readable(error);
                if (smartDialog != null) {
                    boolean microphoneUnavailable = error instanceof SecurityException
                            || voice.isMicrophoneBlocked() || !voice.isMicrophoneReady();
                    String title = microphoneUnavailable ? "Микрофон недоступен"
                            : status == 503 ? "Распознавание прервалось" : "Голосовой ответ прервался";
                    setSmartVoiceState(title, failure + " Нажмите здесь, чтобы повторить.", false);
                    tryStartSmartSpeech();
                    return;
                }
                listeningForQuestion = false;
                voiceState = "Микрофон приостановлен: " + failure;
                if (!voiceUiPending) voiceUiContext = null;
                updateVoiceViews();
                voiceFailures++;
                voiceFailureClient = api;
                boolean retryable = !(error instanceof SecurityException)
                        && (status == 0 || status == 404 || status == 429 || status >= 500);
                if (retryable && voiceFailures <= 3 && visible && voiceEnabled) {
                    long retryDelay = Math.min(12000, 3000L * voiceFailures);
                    voiceRetryNotBefore = SystemClock.uptimeMillis() + retryDelay;
                    handler.removeCallbacks(voiceRetry);
                    handler.postDelayed(voiceRetry, retryDelay);
                } else voiceRetryNotBefore = Long.MAX_VALUE;
            }
        });
        recordedSpeech = new RecordedSpeech(handler, getCacheDir(), new RecordedSpeech.Listener() {
            @Override public void busy(boolean busy, String text) {
                if (busy) {
                    recordedReplyId = ""; recordedReplyDeadline = 0;
                    holdVoice("Озвучиваю ответ • ответьте после озвучки"); heardText = text; updateVoiceViews();
                    if (smartDialog != null) showSmartNarrating();
                } else if (isRecorded()) { voiceBusy = false; handler.post(() -> ensureVoiceStarted(false)); }
            }
            @Override public void completed(RecordedPlaybackQueue.Item item) {
                if (item.id.equals(recordedResultUtterance))
                    scheduleSheetClose(recordedResultSheet, recordedResultCloseDelay);
            }
            @Override public void finished(RecordedPlaybackQueue.Item item) {
                if (!isRecorded() || api == null || !visible || recordedSessionFinished()) return;
                if ("feed".equals(item.source)) return;
                if ("notification".equals(item.source) && (smartDialog == null || !canShowSmartOffer(smartOffer))) return;
                boolean matchesPopup = RecordedReplyBinding.matches(item.id, smartOffer != null,
                        smartOffer == null ? "" : smartOffer.optString("utterance_id"));
                if (item.opensReply && nextTripOrder() == null && item.replyDeadline > api.serverNow() && matchesPopup) {
                    // Audio acknowledgements keep their utterance identity. The
                    // visible CSV notice has its own reply context, even when silent.
                    recordedReplyId = smartOffer == null ? item.id : recordedPopupReplyContext();
                    recordedReplyDeadline = smartOffer == null ? item.replyDeadline
                            : Math.min(item.replyDeadline, recordedPopupReplyDeadline());
                }
                ensureVoiceStarted(false);
            }
            @Override public void failed(String message) { if (visible && isRecorded()) toast(message); }
        });
        // Ordinary feed recommendations stay silent. A live nearby notification
        // owns its own popup/audio context; explicit requested answers also play.
        recordedSpeech.setFeedAllowed(false);
        recordedSpeech.setNotificationsAllowed(false);
        getWindow().setStatusBarColor(BG);
        getWindow().setNavigationBarColor(BG);
        root = new FrameLayout(this);
        root.setBackgroundColor(BG);
        // Android 15 enforces edge-to-edge. Respect system bars and the IME on every supported version.
        root.setOnApplyWindowInsetsListener((view, insets) -> {
            view.setPadding(insets.getSystemWindowInsetLeft(), insets.getSystemWindowInsetTop(),
                    insets.getSystemWindowInsetRight(), insets.getSystemWindowInsetBottom());
            return insets;
        });
        setContentView(root);
        if (state != null) tab = state.getInt("tab", 0);
        String token = preferences.getString("token", "");
        if (!token.isEmpty()) {
            api = new ApiClient(preferences.getString("server", "http://10.0.2.2:8002"), token);
            if (!preferences.getBoolean("recorded_mode", false)) { tripScreenState.beginMutation(); restoreTripCache(); }
        }
        render();
        if (api == null) handler.post(() -> showConnection(false));
    }

    @Override protected void onStart() {
        super.onStart(); visible = true;
        // Returning from another app is a new recovery opportunity after a temporary mic conflict.
        handler.removeCallbacks(voiceRetry);
        voiceFailures = 0; voiceRetryNotBefore = 0;
        if (api != null) refresh();
        handler.postDelayed(pollTask, 4000);
        handler.postDelayed(smartPollTask, 1000);
    }
    @Override protected void onStop() {
        visible = false;
        handler.removeCallbacks(voiceRetry);
        handler.removeCallbacks(voiceAckReset); voiceAcknowledgedUntil = 0;
        voice.stop();
        if (recordedSpeech != null) recordedSpeech.stop();
        recordedPolling = false; recordedCommandPending = false; recordedReplyId = "";
        voiceBusy = false; listeningForQuestion = false;
        updateVoiceViews();
        generation++;
        voiceUiContext = null; voiceUiPending = false; voiceActionFeedback = "";
        refreshing = false; tripRefreshing = false; polling = false; notificationsUpdating = false; tripSkipping = false; zoneUpdating = false; orderSubmitting = false;
        handler.removeCallbacks(pollTask);
        handler.removeCallbacks(smartPollTask);
        smartPolling = false;
        closeSmartOffer();
        if (api != null) api.cancelAll();
        if (connectionClient != null) connectionClient.cancelAll();
        stopSpeechPlayback();
        if (currentSheet != null) currentSheet.dismiss();
        if (connectionDialog != null) connectionDialog.dismiss();
        if (orderDialog != null) orderDialog.dismiss();
        closeOrderDetails();
        mapLoading = false;
        super.onStop();
    }
    @Override protected void onDestroy() { voice.close(); if (recordedSpeech != null) recordedSpeech.close(); executor.shutdownNow(); actionExecutor.shutdownNow(); super.onDestroy(); }
    @Override protected void onSaveInstanceState(Bundle state) { state.putInt("tab", tab); super.onSaveInstanceState(state); }
    @Override public void onBackPressed() {
        if (drawer != null) { root.removeView(drawer); drawer = null; return; }
        if (tripScreenState.isLocked()) {
            toast("Лента будет доступна после завершения поездки"); return;
        }
        if (tab != 0) { tab = 0; render(); return; }
        super.onBackPressed();
    }

    private interface Done<T> { void accept(T result); }
    private <T> void work(Callable<T> task, Done<T> done, Done<Exception> failure) {
        workOn(executor, null, task, done, failure);
    }
    private <T> void actionWork(TripTrace trace, Callable<T> task, Done<T> done, Done<Exception> failure) {
        workOn(actionExecutor, trace, task, done, failure);
    }
    private <T> void workOn(ExecutorService pool, TripTrace trace, Callable<T> task, Done<T> done, Done<Exception> failure) {
        if (trace != null) trace.mark("worker_queued", "");
        final int current = generation;
        pool.submit(() -> {
            if (!visible || current != generation) { if (trace != null) trace.mark("request_cancelled", "Приложение или подключение изменилось"); return; }
            if (trace != null) trace.mark("worker_started", "");
            try {
                T result = task.call();
                handler.post(() -> {
                    if (visible && !isFinishing() && current == generation) {
                        if (trace != null) trace.mark("callback_received", "");
                        done.accept(result);
                    } else if (trace != null) trace.mark("response_discarded", "Экран больше не активен");
                });
            } catch (Exception error) {
                if (trace != null) trace.mark("request_failed", error.getClass().getSimpleName());
                handler.post(() -> { if (visible && !isFinishing() && current == generation) failure.accept(error); });
            }
        });
    }

    private TripTrace tripTrace(String operation, String orderId) {
        return api == null ? null : api.trace(session.optString("run_id"), orderId, operation);
    }

    /** A local frame milestone, independent of server clock and simulation speed. */
    private void markTripFrame(TripTrace trace, String stage) {
        markViewFrame(trace, stage, screen);
    }
    private void markViewFrame(TripTrace trace, String stage, View target) {
        if (trace == null || target == null) return;
        ViewTreeObserver observer = target.getViewTreeObserver();
        observer.addOnDrawListener(new ViewTreeObserver.OnDrawListener() {
            boolean recorded;
            @Override public void onDraw() {
                if (recorded) return;
                recorded = true;
                trace.mark(stage, "Кадр интерфейса подготовлен");
                handler.post(() -> { if (observer.isAlive()) observer.removeOnDrawListener(this); });
            }
        });
        target.invalidate();
    }

    private boolean applyTripSnapshot(JSONObject snapshot, String expectedRun) {
        if (snapshot == null) return false;
        if (isRecorded()) {
            if (!applyRecordedTrip(snapshot, expectedRun)) return false;
            render(); return true;
        }
        JSONObject freshSession = snapshot.optJSONObject("session"), active = snapshot.optJSONObject("order");
        if (freshSession == null || !freshSession.optString("driver_id").equals(session.optString("driver_id"))) return false;
        if (active != null && !"accepted".equals(active.optString("status"))) return false;
        if (!tripScreenState.applyAtomicSnapshot(expectedRun, snapshot.optString("run_id"), freshSession.optString("run_id"),
                freshSession.optString("status"), freshSession.optString("active_order_id"), active == null ? "" : active.optString("order_id"))) return false;
        JSONArray updated = new JSONArray();
        if (active != null) updated.put(active);
        for (int i = 0; i < orders.length(); i++) {
            JSONObject item = orders.optJSONObject(i);
            if (item != null && !"accepted".equals(item.optString("status"))
                    && (active == null || !active.optString("order_id").equals(item.optString("order_id")))) updated.put(item);
        }
        session = freshSession; orders = updated; pendingTripOrder = null;
        connected = true; errorText = "";
        ordersSimulatedAt = session.optString("simulated_at");
        if (session.isNull("queued_order_id")) queuedOrder = null;
        saveTripCache();
        render();
        if (pendingTripTrace != null) { markTripFrame(pendingTripTrace, "trip_screen_ready"); pendingTripTrace = null; }
        return true;
    }

    /** The interactive trip is an overlay: never splice its order into the recorded feed. */
    private boolean applyRecordedTrip(JSONObject snapshot, String expectedRun) {
        if (snapshot == null) return false;
        JSONObject fresh = snapshot.optJSONObject("session"), active = snapshot.optJSONObject("order");
        if (fresh == null || !"recorded_shift".equals(fresh.optString("mode"))
                || !fresh.optString("driver_id").equals(session.optString("driver_id"))) return false;
        if (!expectedRun.equals(snapshot.optString("run_id")) || !expectedRun.equals(fresh.optString("run_id"))) return false;
        recordedSessionGate.select(expectedRun);
        JSONObject recordedState = fresh.optJSONObject("recorded_state");
        if (recordedSessionGate.ended(expectedRun) || recordedState != null && "finished".equals(recordedState.optString("status"))) {
            session = fresh;
            finishRecordedSession(recordedState);
            clearFinishedTripPresentation();
            return true;
        }
        if (active != null && !"accepted".equals(active.optString("status"))) return false;
        if (!tripScreenState.applyAtomicSnapshot(expectedRun, snapshot.optString("run_id"), fresh.optString("run_id"),
                fresh.optString("status"), fresh.optString("active_order_id"), active == null ? "" : active.optString("order_id"))) return false;
        session = fresh; recordedActiveOrder = active; queuedOrder = snapshot.optJSONObject("queued_order");
        pendingTripOrder = null; connected = true; errorText = "";
        synchronizeQueuedSmart();
        return true;
    }

    private void synchronizeQueuedSmart() {
        boolean reserved = nextTripOrder() != null;
        boolean popupAllowed = canShowSmartOffer(smartOffer);
        if (isRecorded()) {
            recordedSpeech.setOffersAllowed(!reserved);
            recordedSpeech.setNotificationUtterance(popupAllowed && smartDialog != null
                    ? ConnectionIdentity.clean(smartOffer.optString("utterance_id")) : "");
            recordedSpeech.setNotificationsAllowed(popupAllowed && smartDialog != null);
        }
        if (!popupAllowed && smartDialog != null) closeSmartOffer();
        if (reserved) {
            if (!recordedReplyId.isEmpty()) voice.pauseRecognition();
            recordedReplyId = ""; recordedReplyDeadline = 0;
            if (smartDialog != null) closeSmartOffer();
        }
    }

    private boolean canShowSmartOffer(JSONObject offer) {
        JSONObject order = offer == null ? null : offer.optJSONObject("order");
        if (order == null || ConnectionIdentity.clean(order.optString("order_id")).isEmpty()
                || ConnectionIdentity.clean(offer.optString("id")).isEmpty()
                || !session.optString("run_id").equals(offer.optString("run_id"))) return false;
        double ttl = offer.optDouble("ttl_seconds", 0);
        if (!Double.isFinite(ttl) || ttl <= 0) return false;
        if (isRecorded() && (api == null || !Double.isFinite(api.serverNow()) || !Double.isFinite(offer.optDouble("expires_epoch_ms", Double.NaN))
                || offer.optDouble("expires_epoch_ms", 0) <= api.serverNow())) return false;
        JSONObject active = currentTripOrder();
        boolean unobstructed = drawer == null && currentSheet == null && orderDetailsDialog == null && orderDialog == null
                && (connectionDialog == null || !connectionDialog.isShowing());
        boolean tripVisible = unobstructed && activeTripView != null && screen == activeTripView && activeTripView.getParent() == root;
        boolean feedVisible = unobstructed && tab == 0 && renderedTab == 0 && screen != null
                && screen != activeTripView && screen.getParent() == root;
        String kind = offer.optString("context_kind");
        String origin = "trip".equals(kind) ? active == null ? "" : active.optString("to_zone") : session.optString("zone");
        // The current modal may show its own in-flight response. Pending work
        // suppresses new offers, without dismissing this retryable request.
        boolean currentSubmitting = smartDialog != null && smartOffer == offer && (smartSubmitting || recordedCommandPending);
        return visible && connected && notificationsEnabled() && !recordedSessionFinished()
                && !orderSubmitting && !tripSkipping && !zoneUpdating && !notificationsUpdating
                && ((!voiceUiPending && !recordedCommandPending) || currentSubmitting)
                && SmartOfferPolicy.canShow(tripScreenState, tripVisible, feedVisible,
                    session.optString("status"), session.optString("active_order_id"),
                    active == null ? "" : active.optString("status"),
                    active == null ? "" : active.optString("order_id"), nextTripOrder() != null,
                    kind, offer.optString("current_order_id"), offer.optString("origin_zone"), origin);
    }

    /** Active-trip state must not wait behind full feed or income refreshes. */
    private void refreshTrip() {
        if (api == null || tripRefreshing || orderSubmitting || tripSkipping || smartSubmitting || zoneUpdating || notificationsUpdating) return;
        tripRefreshing = true;
        final int revision = stateRevision;
        final String run = session.optString("run_id");
        ApiClient client = api;
        TripTrace trace = pendingTripTrace;
        actionWork(trace, () -> client.traced(trace).get("/demo/trip-state"), result -> {
            tripRefreshing = false;
            if (revision != stateRevision || client != api) { refresh(); return; }
            if (!run.equals(session.optString("run_id")) || !run.equals(result.optString("run_id"))) {
                stateRevision++; clearSessionViews(); tripScreenState.beginMutation(); refreshFull(); return;
            }
            if (!applyTripSnapshot(result, run)) { handler.postDelayed(this::refresh, 600); return; }
            updateOrderDetails(); updateSmartMap(); loadCityMap(false); ensureVoiceStarted(true);
            if (!tripScreenState.isLocked()) refreshFull();
        }, error -> {
            tripRefreshing = false;
            if (revision != stateRevision || client != api) { refresh(); return; }
            // Older servers can still reconcile through the full snapshot.
            if (error instanceof ApiClient.ApiException && ((ApiClient.ApiException)error).status == 404) { refreshFull(); return; }
            connected = false; errorText = readable(error); render(); updateOrderDetails();
        });
    }

    private void refresh() {
        if (tripScreenState.isLocked()) { refreshTrip(); return; }
        refreshFull();
    }
    private void refreshFull() {
        if (api == null || refreshing || notificationsUpdating || tripSkipping || zoneUpdating || orderSubmitting || smartSubmitting || recordedCommandPending) return;
        refreshing = true;
        final int revision = stateRevision;
        ApiClient client = api;
        work(() -> {
            if (revision != stateRevision) return null;
            JSONObject freshSession = client.get("/demo/session");
            if (revision != stateRevision) return null;
            JSONObject freshOrders = client.get("/demo/orders");
            if (revision != stateRevision) return null;
            JSONObject notices = "recorded_shift".equals(freshSession.optString("mode")) ? client.get("/demo/recorded/notifications") : null;
            JSONObject freshIncome = client.get("/demo/income");
            JSONObject trip = notices == null ? null : client.get("/demo/trip-state");
            return new JSONObject[]{trip == null ? freshSession : trip.optJSONObject("session"), freshOrders, freshIncome, notices, trip};
        }, result -> {
            if (revision != stateRevision) { refreshing = false; refresh(); return; }
            // Keep the list the driver began referring to stable until the command is resolved.
            if (voiceUiContext != null && !"recorded_shift".equals(result[0].optString("mode"))) { refreshing = false; return; }
            String sessionRun = result[0].optString("run_id"), ordersRun = result[1].optString("run_id"), incomeRun = result[2].optString("run_id");
            if ((!sessionRun.isEmpty() && !ordersRun.isEmpty() && !sessionRun.equals(ordersRun))
                    || (!sessionRun.isEmpty() && !incomeRun.isEmpty() && !sessionRun.equals(incomeRun))
                    || (result[3] != null && !sessionRun.equals(result[3].optString("run_id")))) {
                refreshing = false; clearSessionViews(); tripScreenState.beginMutation();
                errorText = ""; render();
                handler.postDelayed(() -> { if (visible && api == client) refresh(); }, 500);
                return;
            }
            JSONArray freshOrders = result[1].optJSONArray("orders");
            boolean recorded = "recorded_shift".equals(result[0].optString("mode"));
            client.setRecorded(recorded);
            preferences.edit().putBoolean("recorded_mode", recorded).apply();
            JSONObject freshActive = acceptedOrder(freshOrders);
            if (!recorded && !tripScreenState.applySnapshot(result[0].optString("status"), result[0].optString("active_order_id"),
                    freshActive == null ? "" : freshActive.optString("order_id"))) {
                refreshing = false;
                errorText = "";
                render();
                handler.postDelayed(() -> { if (visible && api == client) refresh(); }, 600);
                return;
            }
            refreshing = false; connected = true; errorText = "";
            String previousRun = session.optString("run_id");
            String previousActive = session.optString("active_order_id");
            session = result[0]; orders = result[1].optJSONArray("orders"); income = result[2];
            recordedSnapshot = result[1].optString("snapshot_id");
            recordedNotifications = result[3] == null ? new JSONArray() : result[3].optJSONArray("notifications");
            if (recordedNotifications == null) recordedNotifications = new JSONArray();
            if (!previousRun.equals(session.optString("run_id"))) {
                recordedSpeech.stop(); recordedReplyId = ""; recordedReplyDeadline = 0;
                voice.stop(); voiceFailures = 0; voiceRetryNotBefore = 0;
                voiceUiContext = null;
            }
            pendingTripOrder = null;
            if (!previousActive.equals(session.optString("active_order_id")) && orderDialog != null) orderDialog.dismiss();
            ordersSimulatedAt = result[1].optString("simulated_at", session.optString("simulated_at"));
            if (!previousRun.equals(session.optString("run_id")) || session.isNull("queued_order_id")) queuedOrder = null;
            if (recorded && !applyRecordedTrip(result[4], sessionRun)) {
                handler.postDelayed(() -> { if (visible && api == client) refreshFull(); }, 500); return;
            }
            if (smartOffer != null && (!smartOffer.optString("run_id").equals(session.optString("run_id"))
                    || !notificationsEnabled())) closeSmartOffer();
            if (orders == null) orders = new JSONArray();
            if (!recorded) saveTripCache();
            if (tripScreenState.isLocked() && orderDetailsDialog != null && !detailQueued) closeOrderDetails();
            if (drawer == null) render();
            if (pendingTripTrace != null) { markTripFrame(pendingTripTrace, "trip_screen_ready"); pendingTripTrace = null; }
            updateOrderDetails(); updateSmartMap();
            loadCityMap(false);
            ensureVoiceStarted(true);
        }, error -> {
            if (revision != stateRevision) { refreshing = false; refresh(); return; }
            refreshing = false; connected = false; errorText = readable(error); voice.stop(); render(); updateOrderDetails();
        });
    }

    private final Runnable pollTask = new Runnable() {
        @Override public void run() {
            if (!visible) return;
            if (isRecorded()) { refreshFull(); handler.postDelayed(this, 500); return; }
            if (api != null && connected && !polling && notificationsEnabled() && !notificationsUpdating) {
                polling = true;
                final int revision = stateRevision;
                ApiClient client = api;
                work(() -> client.get("/me/notifications?after_id=" + lastNotification), result -> {
                    polling = false;
                    if (revision != stateRevision) return;
                    JSONArray items = result.optJSONArray("notifications");
                    if (items != null && items.length() > 0) {
                        JSONObject item = items.optJSONObject(items.length() - 1);
                        if (item != null) {
                            lastNotification = item.optLong("id", lastNotification);
                        }
                    }
                }, error -> {
                    if (revision != stateRevision) { polling = false; return; }
                    polling = false; connected = false; errorText = readable(error); voice.stop(); render();
                });
            }
            if (api != null && !notificationsUpdating && !tripSkipping) refresh();
            handler.postDelayed(this, 6000);
        }
    };

    private final Runnable smartPollTask = new Runnable() {
        @Override public void run() {
            if (!visible) return;
            if (isRecorded()) { pollRecordedSpeech(); handler.postDelayed(this, 350); return; }
            if (api != null && connected && !smartPolling && !smartSubmitting && !tripSkipping && !notificationsUpdating && !zoneUpdating && !orderSubmitting) {
                smartPolling = true;
                final int revision = stateRevision;
                ApiClient client = api;
                work(() -> client.get("/demo/smart-offer"), response -> {
                    smartPolling = false;
                    if (revision != stateRevision) return;
                    if (!response.optString("run_id").equals(session.optString("run_id"))) return;
                    queuedOrder = response.optJSONObject("queued_order");
                    synchronizeQueuedSmart();
                    saveTripCache(); updateActiveTrip(); updateOrderDetails();
                    JSONObject offer = response.optJSONObject("offer");
                    if (!canShowSmartOffer(offer)) {
                        if (smartDialog != null) closeSmartOffer();
                        return;
                    }
                    if (!offer.optString("run_id").equals(session.optString("run_id"))) return;
                    if (smartOffer != null && smartOffer.optString("id").equals(offer.optString("id"))) {
                        smartOffer = offer;
                        smartDeadline = Math.min(smartDeadline, SystemClock.elapsedRealtime() + (long)(offer.optDouble("ttl_seconds") * 1000));
                    } else if (!offer.optString("id").equals(preferences.getString("last_smart_offer", ""))) {
                        showSmartOffer(offer);
                    }
                }, error -> {
                    smartPolling = false;
                    if (revision != stateRevision || smartDialog == null || smartSubmitting) return;
                    int status = error instanceof ApiClient.ApiException ? ((ApiClient.ApiException)error).status : 0;
                    if (status == 401 || status == 404 || status == 409) closeSmartOffer();
                    else setSmartVoiceState("Связь нестабильна", "Таймер идёт. Можно повторить действие.", false);
                });
            }
            handler.postDelayed(this, 2000);
        }
    };

    private boolean isRecorded() { return "recorded_shift".equals(session.optString("mode")); }

    private boolean recordedSessionFinished() {
        return isRecorded() && recordedSessionGate.ended(session.optString("run_id"));
    }

    private void clearFinishedTripPresentation() {
        recordedActiveOrder = null; queuedOrder = null; pendingTripOrder = null; pendingTripTrace = null;
        tripScreenState.reset();
        put(session, "status", "available"); put(session, "active_order_id", JSONObject.NULL); put(session, "queued_order_id", JSONObject.NULL);
        JSONObject state = session.optJSONObject("recorded_state");
        if (state != null) put(state, "status", "finished");
        orders = new JSONArray(); recordedNotifications = new JSONArray(); recordedSnapshot = "";
    }

    /** Finish UI ownership once; retain the connection so a new server run can be selected. */
    private void finishRecordedSession(JSONObject state) {
        if (!isRecorded() || state == null) return;
        String run = session.optString("run_id");
        if (!recordedSessionGate.finish(run, state.optString("status"))) return;
        stateRevision++; recordedCommandPending = false; voiceUiPending = false; voiceUiContext = null;
        recordedReplyId = ""; recordedReplyDeadline = 0; listeningForQuestion = false; heardText = "";
        recordedResultSheet = null; recordedResultUtterance = ""; recordedResultCloseDelay = 0;
        handler.removeCallbacks(voiceRetry); handler.removeCallbacks(voiceAckReset); voiceAcknowledgedUntil = 0;
        voice.stop(); recordedSpeech.setAllowed(false); recordedSpeech.stop(); stopSpeechPlayback();
        if (orderDialog != null) orderDialog.dismiss();
        closeSmartOffer(); closeOrderDetails(); dismissSheet();
        if (drawer != null) { root.removeView(drawer); drawer = null; }
        clearFinishedTripPresentation();
        voiceBusy = false; voiceState = "Сессия симуляции завершена"; tab = 0;
        render(); updateVoiceViews();
        toast("Сессия симуляции завершена");
    }

    private void pollRecordedSpeech() {
        if (!visible || !isRecorded() || api == null || !connected || recordedPolling) return;
        final ApiClient client = api;
        final String run = session.optString("run_id");
        final int revision = stateRevision;
        recordedPolling = true;
        work(() -> client.get("/demo/recorded/utterances"), result -> {
            recordedPolling = false;
            if (api != client || !isRecorded() || revision != stateRevision) return;
            if (!run.equals(result.optString("run_id"))) {
                recordedSpeech.stop(); recordedReplyId = ""; refreshFull(); return;
            }
            JSONObject playbackState = result.optJSONObject("state");
            if (playbackState != null) put(session, "recorded_state", playbackState);
            finishRecordedSession(playbackState);
            if (recordedSessionFinished() || recordedCommandPending) return;
            synchronizeQueuedSmart();
            JSONObject offer = result.optJSONObject("smart_offer");
            if (!canShowSmartOffer(offer)) offer = null;
            if (offer == null) {
                if (smartDialog != null && !recordedCommandPending) closeSmartOffer();
            } else if (smartOffer != null && smartOffer.optString("id").equals(offer.optString("id"))) {
                smartOffer = offer; // Narration may become available after the CSV notification appears.
                smartDeadline = Math.min(smartDeadline, SystemClock.elapsedRealtime()
                        + (long)Math.max(0, offer.optDouble("expires_epoch_ms", client.serverNow()) - client.serverNow()));
            } else if (!recordedCommandPending && orderDialog == null && smartPriceDialog == null
                    && voiceUiContext == null && !offer.optString("id").equals(preferences.getString("last_smart_offer", ""))) {
                showSmartOffer(offer);
            }
            synchronizeQueuedSmart();
            recordedSpeech.setAllowed(!recordedCommandPending && voiceUiContext == null && orderDialog == null && smartPriceDialog == null);
            recordedSpeech.update(client, result);
            if (playbackState == null || !"running".equals(playbackState.optString("status"))) {
                recordedReplyId = ""; recordedReplyDeadline = 0;
                voice.stop();
            }
            ensureVoiceStarted(false);
        }, error -> { recordedPolling = false; });
    }

    private void submitRecordedCommand(String text, String source, String speechEventId, JSONObject selected) {
        submitRecordedCommand(text, source, speechEventId, selected, "");
    }

    private void submitRecordedCommand(String text, String source, String speechEventId, JSONObject selected, String requestedAction) {
        submitRecordedCommand(text, source, speechEventId, selected, requestedAction, null);
    }

    private void submitRecordedCommand(String text, String source, String speechEventId, JSONObject selected, String requestedAction, JSONObject advice) {
        if (!isRecorded() || !requireConnection() || recordedCommandPending) return;
        if (recordedSessionFinished()) { voiceUiContext = null; toast("Сессия завершена. Запустите новую запись в панели сервера."); return; }
        if ("voice".equals(source) && speechEventId.isEmpty()) {
            voiceUiContext = null; toast("Не получен идентификатор распознавания. Повторите запрос."); resumeVoice(); return;
        }
        final ApiClient client = api;
        final String run = session.optString("run_id");
        final UiVoiceContext captured = voiceUiContext == null ? captureVoiceUiContext() : voiceUiContext;
        boolean recordedReply = "voice".equals(source) && RecordedReplyBinding.canReply(recordedReplyId,
                recordedReplyDeadline, client.serverNow(), smartOffer != null,
                recordedPopupReplyContext());
        if ("voice".equals(source) && !recordedReply && (!captured.matchesRecorded() || !captured.guard.consume())) {
            voiceUiContext = null;
            toast("Экран или поездка изменились. Повторите команду.");
            resumeVoice(); return;
        }
        final TripTrace trace = client.recordedTrace(run, selected == null ? "" : selected.optString("order_id"),
                !requestedAction.isEmpty() ? "assistant" : "voice".equals(source) ? "voice_command"
                        : smartOffer != null ? "smart_reply" : "Заверши поездку".equals(text) ? "complete"
                        : selected != null ? "accept" : "voice_command");
        JSONObject context;
        try { context = new JSONObject(captured.context.toString()); }
        catch (Exception error) { context = new JSONObject(); }
        put(context, "run_id", run);
        if (selected != null) {
            put(context, "selected_order_id", selected.optString("order_id"));
            String notificationId = ConnectionIdentity.clean(selected.optString("recorded_notification_id"));
            if (notificationId.isEmpty() && selected.optString("order_id").equals(detailOrderId))
                notificationId = detailRecordedNotification;
            if (!notificationId.isEmpty()) put(context, "notification_id", notificationId);
            if ("after_dropoff".equals(requestedAction)) put(context, "dropoff_zone", selected.optString("to_zone"));
        }
        if (advice != null && advice.has("dropoff_zone")) put(context, "dropoff_zone", advice.optString("dropoff_zone"));
        if (smartOffer != null) {
            put(context, "notification_id", smartOffer.optString("notification_id"));
            JSONObject smartOrder = smartOffer.optJSONObject("order");
            if (smartOrder != null) put(context, "selected_order_id", smartOrder.optString("order_id"));
        }
        if (recordedReply) {
            boolean notificationContext = smartOffer != null && recordedReplyId.equals(
                    ConnectionIdentity.clean(smartOffer.optString("reply_context_id")));
            put(context, notificationContext ? "reply_context_id" : "reply_utterance_id", recordedReplyId);
            put(context, "selected_order_id", JSONObject.NULL);
        }
        JSONObject request = obj("text", text, "source", source, "context", context);
        if (!requestedAction.isEmpty()) put(request, "requested_action", requestedAction);
        if ("button".equals(source)) put(request, "event_id", java.util.UUID.randomUUID().toString());
        if (!speechEventId.isEmpty()) put(request, "speech_event_id", speechEventId);
        recordedCommandPending = true; voiceUiContext = null; stateRevision++;
        recordedSpeech.setAllowed(false);
        recordedSpeech.stop();
        recordedReplyId = ""; recordedReplyDeadline = 0;
        holdVoice("Обрабатываю запрос…");
        updateActiveTrip();
        actionWork(trace, () -> client.traced(trace).post("/demo/recorded/command", request), result -> {
            if (client != api || !isRecorded() || !run.equals(session.optString("run_id")) || recordedSessionGate.ended(run)) {
                if (trace != null) trace.mark("response_discarded", "Подключение или запись изменились");
                return;
            }
            recordedCommandPending = false;
            if (trace != null) trace.bindOrder(result.optString("order_id"));
            stateRevision++;
            if (smartDialog != null) closeSmartOffer();
            if (orderDialog != null) orderDialog.dismiss();
            boolean tripChanged = applyTripSnapshot(result.optJSONObject("trip_snapshot"), run);
            if (recordedSessionGate.ended(run)) return;
            String resultStatus = result.optString("status");
            if (tripChanged && ("accepted".equals(resultStatus) || "queued".equals(resultStatus) || "completed".equals(resultStatus))) {
                closeOrderDetails(); dismissSheet();
            }
            String action = result.optString("ui_action");
            if (("orders".equals(action) || "income".equals(action) || "priority".equals(action)
                    || "payment".equals(action) || "zone".equals(action)) && !tripScreenState.isLocked()) {
                closeOrderDetails(); dismissSheet();
                tab = "income".equals(action) ? 1 : "priority".equals(action) ? 2 : "payment".equals(action) ? 3 : "zone".equals(action) ? 4 : 0;
                render();
            } else if ("help".equals(action)) {
                showAssistant(currentTripOrder());
            } else if ("open_details".equals(action)) {
                String id = result.optString("order_id");
                JSONObject next = nextTripOrder();
                if (findOrder(id) != null) showOrderDetails(id, next != null && id.equals(next.optString("order_id")));
            } else if ("close".equals(action)) {
                if (orderDetailsDialog != null) closeOrderDetails(); else if (currentSheet != null) dismissSheet();
                else if (drawer != null) { root.removeView(drawer); drawer = null; }
                else if (tab == 4 && !tripScreenState.isLocked()) { tab = 0; render(); }
            } else if (action.startsWith("scroll_")) {
                ScrollView scroll = orderDetailsDialog != null ? detailScroll : currentSheet != null || drawer != null ? null : contentScroll;
                if (scroll != null) scroll.smoothScrollBy(0, (int)(scroll.getHeight() * .8) * (action.endsWith("up") ? -1 : 1));
                else toast("Этот экран не прокручивается");
            }
            JSONObject answer = result.optJSONObject("assistant_result");
            if (answer != null) {
                JSONObject shownRequest = obj("action", requestedAction.isEmpty() ? "auto" : requestedAction, "text", text);
                if (selected != null) put(shownRequest, "order_id", selected.optString("order_id"));
                else put(shownRequest, "order_id", result.optString("order_id", request.optJSONObject("context").optString("selected_order_id")));
                if (answer.has("order_id") && !answer.isNull("order_id")) put(shownRequest, "order_id", answer.optString("order_id"));
                recordedResultUtterance = ConnectionIdentity.clean(result.optString("utterance_id"));
                showResult(answer, shownRequest, trace);
            } else if ("bid_submitted".equals(result.optString("status"))) {
                toast("Ставка предложена. Согласие пассажира не моделируется.");
            }
            voiceBusy = false; recordedSpeech.setAllowed(true); pollRecordedSpeech(); ensureVoiceStarted(false);
            refreshFull(); updateActiveTrip();
            if (tripChanged && ("accepted".equals(resultStatus) || "queued".equals(resultStatus) || "completed".equals(resultStatus)))
                markTripFrame(trace, "trip_screen_ready");
            View shown = currentSheet != null && currentSheet.getWindow() != null ? currentSheet.getWindow().getDecorView()
                    : orderDetailsDialog != null && orderDetailsDialog.getWindow() != null ? orderDetailsDialog.getWindow().getDecorView() : screen;
            markViewFrame(trace, "response_shown", shown);
        }, error -> {
            if (client != api || !run.equals(session.optString("run_id")) || recordedSessionGate.ended(run)) return;
            recordedCommandPending = false; stateRevision++; voiceBusy = false; recordedSpeech.setAllowed(true);
            smartSubmitting = false; setSmartControlsEnabled(smartActions, true);
            toast(readable(error)); ensureVoiceStarted(false); refreshFull(); updateActiveTrip();
        });
    }

    private final Runnable smartTick = new Runnable() {
        @Override public void run() {
            if (smartDialog == null) return;
            if (!canShowSmartOffer(smartOffer)) { closeSmartOffer(); return; }
            long remaining = Math.max(0, smartDeadline - SystemClock.elapsedRealtime());
            if (remaining == 0) { closeSmartOffer(); return; }
            if (smartTimer != null) {
                smartTimer.fraction = Math.min(1f, remaining / (float)SMART_OFFER_MILLIS); smartTimer.invalidate();
                smartTimer.setContentDescription("На ответ " + ((remaining + 999) / 1000) + " секунд");
            }
            handler.postDelayed(this, 80);
        }
    };

    private void showSmartOffer(JSONObject offer) {
        if (!canShowSmartOffer(offer)) return;
        JSONObject order = offer.optJSONObject("order");
        if (order == null || offer.optDouble("ttl_seconds") <= 0) return;
        closeSmartOffer();
        if (orderDialog != null) orderDialog.dismiss();
        closeOrderDetails();
        dismissSheet(); holdVoice(isRecorded() ? "Готовим голосовой ответ" : "Озвучиваю заказ • ответьте после озвучки");
        smartOffer = offer; smartSubmitting = false; smartHeardText = "";
        if (isRecorded()) { recordedReplyId = ""; recordedReplyDeadline = 0; voiceUiContext = null; }
        preferences.edit().putString("last_smart_offer", offer.optString("id")).apply();
        Dialog dialog = new Dialog(this); dialog.requestWindowFeature(Window.FEATURE_NO_TITLE);
        smartDialog = dialog;
        LinearLayout wrapper = column(); wrapper.setId(R.id.smart_offer);
        wrapper.setBackground(background(BG, 20, 0)); wrapper.setClipToOutline(true);
        ScrollView scroll = new ScrollView(this); scroll.setId(R.id.smart_scroll); scroll.setFillViewport(true);
        LinearLayout panel = column(); scroll.addView(panel);
        wrapper.addView(scroll, new LinearLayout.LayoutParams(-1, 0, 1));

        FrameLayout mapFrame = new FrameLayout(this); mapFrame.setMinimumHeight(dp(240));
        panel.addView(mapFrame, new LinearLayout.LayoutParams(-1, 0, 1));
        smartMap = new OrderMapView(this); smartMap.setId(R.id.smart_map);
        mapFrame.addView(smartMap, new FrameLayout.LayoutParams(-1, -1));
        TextView title = text("Заказ", 27, TEXT, true); title.setGravity(Gravity.CENTER); title.setPadding(0, dp(8), 0, dp(8));
        mapFrame.addView(title, new FrameLayout.LayoutParams(-1, dp(52), Gravity.TOP));
        smartMapStatus = text("Загружаем карту…", 12, TEXT, false);
        smartMapStatus.setPadding(dp(10), dp(6), dp(10), dp(6)); smartMapStatus.setGravity(Gravity.CENTER);
        smartMapStatus.setBackground(background(ORDER_CARD, 8, 0));
        FrameLayout.LayoutParams mapStatusParams = new FrameLayout.LayoutParams(-2, -2, Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL);
        mapStatusParams.bottomMargin = dp(8); mapFrame.addView(smartMapStatus, mapStatusParams);
        smartMapStatus.setOnClickListener(v -> loadCityMap(true));
        appendOrderSummary(panel, order, false, true);

        LinearLayout footer = column(); footer.setId(R.id.smart_footer); footer.setPadding(dp(14), dp(4), dp(14), dp(12));
        wrapper.addView(footer, new LinearLayout.LayoutParams(-1, -2));
        smartTimer = new SmartTimer(); smartTimer.setId(R.id.smart_timer);
        smartTimer.fraction = Math.min(1f, (float)(offer.optDouble("ttl_seconds") * 1000 / SMART_OFFER_MILLIS));
        footer.addView(smartTimer, new LinearLayout.LayoutParams(-1, dp(20)));
        smartActions = column(); footer.addView(smartActions, new LinearLayout.LayoutParams(-1, -2));
        smartVoicePanel = new SmartVoiceView(this); smartVoicePanel.setId(R.id.smart_voice_panel);
        smartVoicePanel.getStatusView().setId(R.id.smart_voice_status);
        smartVoicePanel.setOnClickListener(v -> {
            if (smartSubmitting || smartPriceDialog != null) return;
            if (isSmartNarrating()) { showSmartNarrating(); return; }
            voice.pauseRecognition(); startSmartListening();
        });
        smartActions.addView(smartVoicePanel, new LinearLayout.LayoutParams(-1, -2));
        setSmartVoiceState(isRecorded() ? "Готовим голосовой канал" : "Озвучиваю заказ",
                isRecorded() ? "Можно выбрать действие кнопкой" : "После озвучки можно ответить голосом", false);

        LinearLayout bids = row();
        LinearLayout.LayoutParams bidsParams = new LinearLayout.LayoutParams(-1, -2); bidsParams.topMargin = dp(8);
        smartActions.addView(bids, bidsParams);
        double plus30Price = quickOfferPrice(order, 30), plus50Price = quickOfferPrice(order, 50);
        TextView plus30 = detailBidButton(money(plus30Price), FREE_SWITCH, R.id.smart_plus30,
                "Предложить " + money(plus30Price) + ": цена пассажира плюс 30 рублей",
                v -> submitSmartReply(obj("action", "bid", "price", plus30Price)));
        TextView plus50 = detailBidButton(money(plus50Price), FREE_SWITCH, R.id.smart_plus50,
                "Предложить " + money(plus50Price) + ": цена пассажира плюс 50 рублей",
                v -> submitSmartReply(obj("action", "bid", "price", plus50Price)));
        enable(plus30, validOfferPrice(plus30Price)); enable(plus50, validOfferPrice(plus50Price));
        addDetailBid(bids, plus30, 0); addDetailBid(bids, plus50, 1);
        double aiPrice = order.optDouble("ai_recommended_price", Double.NaN);
        TextView proposeAi = detailBidButton(money(aiPrice), ORDER_AI, R.id.smart_ai_propose,
                validOfferPrice(aiPrice) ? "Предложить ставку AI " + money(aiPrice) : "Ставка AI недоступна",
                v -> submitSmartReply(obj("action", "bid", "price", aiPrice)));
        enable(proposeAi, validOfferPrice(aiPrice)); addDetailBid(bids, proposeAi, 2);
        FrameLayout custom = new FrameLayout(this); custom.setBackground(background(FREE_SWITCH, 14, 0));
        custom.setId(R.id.smart_custom); custom.setContentDescription("Предложить свою цену"); custom.setFocusable(true);
        custom.addView(new Icon("edit", CARD), new FrameLayout.LayoutParams(dp(26), dp(26), Gravity.CENTER));
        custom.setOnClickListener(v -> showSmartPriceDialog()); addDetailBid(bids, custom, 3);
        TextView accept = detailActionButton("Принять за " + money(order.optDouble("offered_price")), FREE_SWITCH, CARD,
                v -> submitSmartReply(obj("action", "accept"))); accept.setId(R.id.smart_accept);
        LinearLayout.LayoutParams acceptParams = new LinearLayout.LayoutParams(-1, dp(48)); acceptParams.topMargin = dp(8);
        smartActions.addView(accept, acceptParams);

        dialog.setContentView(wrapper); dialog.setCanceledOnTouchOutside(false);
        dialog.setOnCancelListener(d -> submitSmartReply(obj("action", "skip")));
        dialog.setOnDismissListener(d -> { if (smartDialog == dialog) closeSmartOffer(); });
        Window window = dialog.getWindow();
        if (window != null) {
            window.setBackgroundDrawableResource(android.R.color.transparent); window.addFlags(WindowManager.LayoutParams.FLAG_DIM_BEHIND);
            window.setDimAmount(.7f); window.setGravity(Gravity.BOTTOM);
            window.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);
        }
        dialog.show();
        smartDeadline = SystemClock.elapsedRealtime() + (long)(Math.min(30, offer.optDouble("ttl_seconds")) * 1000);
        if (window != null) window.setLayout(Math.min(getResources().getDisplayMetrics().widthPixels - dp(12), dp(652)),
                (int)(getResources().getDisplayMetrics().heightPixels * .88));
        updateSmartMap(); loadCityMap(true);
        wrapper.performHapticFeedback(HapticFeedbackConstants.LONG_PRESS);
        handler.post(smartTick);
        if (isRecorded()) {
            recordedSpeech.setNotificationUtterance(ConnectionIdentity.clean(offer.optString("utterance_id")));
            recordedSpeech.setNotificationsAllowed(true);
            smartDeadline = SystemClock.elapsedRealtime() + (long)Math.max(0,
                    Math.min(SMART_OFFER_MILLIS, offer.optDouble("expires_epoch_ms", api.serverNow()) - api.serverNow()));
            voiceBusy = recordedSpeech.busy();
            if (voiceBusy) showSmartNarrating();
            else { showSmartListeningReady(); ensureVoiceStarted(false); }
        } else speakSmartOffer(offer);
    }

    private void setSmartVoiceState(String title, String subtitle, boolean listening) {
        if (smartVoicePanel != null) smartVoicePanel.setState(title, subtitle, listening);
    }

    private void updateSmartMap() {
        if (smartDialog == null || smartMap == null || smartOffer == null) return;
        JSONObject order = smartOffer.optJSONObject("order");
        if (order == null) return;
        smartMap.setData(mapClient == api ? mapLayout : null, session.optString("zone"), order.optString("from_zone"), order.optString("to_zone"));
        boolean ready = mapClient == api && mapLayout != null;
        if (smartMapStatus != null) {
            smartMapStatus.setVisibility(ready ? View.GONE : View.VISIBLE);
            smartMapStatus.setText(mapError.isEmpty() ? "Загружаем карту…" : "Карта недоступна · повторить");
            smartMapStatus.setContentDescription(mapError.isEmpty() ? "Загружаем карту" : mapError + ". Повторить загрузку карты");
        }
    }

    private void showSmartPriceDialog() {
        if (smartOffer == null || smartSubmitting || smartPriceDialog != null || !isCurrentSmartOffer(smartOffer.optString("id"))) return;
        final String offerId = smartOffer.optString("id");
        stopSpeechPlayback(); voice.pauseRecognition();
        setSmartVoiceState("Ваша цена", "Введите сумму. Таймер продолжает идти.", false);
        LinearLayout content = column(); content.setPadding(dp(20), dp(8), dp(20), 0);
        EditText amount = input("Ваша ставка, ₽", ""); amount.setId(R.id.smart_price_input);
        amount.setInputType(InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_DECIMAL);
        content.addView(amount, new LinearLayout.LayoutParams(-1, -2));
        AlertDialog priceDialog = new AlertDialog.Builder(this).setTitle("Предложить свою цену").setView(content)
                .setPositiveButton("Предложить", null).setNegativeButton("Отмена", null).create();
        smartPriceDialog = priceDialog;
        priceDialog.setOnDismissListener(d -> {
            if (smartPriceDialog != priceDialog) return;
            smartPriceDialog = null;
            if (isCurrentSmartOffer(offerId) && !smartSubmitting) startSmartListening();
        });
        priceDialog.setOnShowListener(d -> {
            TextView send = priceDialog.getButton(AlertDialog.BUTTON_POSITIVE); send.setId(R.id.smart_price_submit);
            send.setOnClickListener(v -> {
                if (!isCurrentSmartOffer(offerId)) { closeSmartPriceDialog(); return; }
                double price;
                try { price = Double.parseDouble(amount.getText().toString().trim().replace(',', '.')); }
                catch (NumberFormatException error) { amount.setError("Введите сумму"); return; }
                if (!validOfferPrice(price)) { amount.setError("От 0,01 до 100 000 ₽, до двух знаков после запятой"); return; }
                submitSmartReply(obj("action", "bid", "price", price));
            });
            amount.requestFocus();
            if (priceDialog.getWindow() != null) priceDialog.getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_VISIBLE);
        });
        priceDialog.show();
    }

    private void closeSmartPriceDialog() {
        Dialog previous = smartPriceDialog; smartPriceDialog = null;
        if (previous != null) previous.dismiss();
    }

    private void speakSmartOffer(JSONObject offer) {
        stopSpeechPlayback();
        voice.pauseRecognition();
        audioPending = true; final int attempt = ++audioGeneration;
        showSmartNarrating();
        final String id = offer.optString("id"); ApiClient client = api;
        work(() -> client.audio(obj("text", offer.optString("speech_text"))), wav -> {
            if (attempt != audioGeneration || !isCurrentSmartOffer(id)) return;
            try {
                releaseAudio(); audioFile = File.createTempFile("smart-offer-", ".wav", getCacheDir());
                try (FileOutputStream stream = new FileOutputStream(audioFile)) { stream.write(wav); }
                MediaPlayer media = new MediaPlayer(); player = media;
                // Playback uses the assistant/media route; echo processing belongs to AudioRecord.
                media.setAudioAttributes(new AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_ASSISTANT).setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build());
                media.setDataSource(audioFile.getAbsolutePath());
                media.setOnPreparedListener(prepared -> {
                    if (player == prepared && attempt == audioGeneration && isCurrentSmartOffer(id)) {
                        smartPreparedAudio = prepared; tryStartSmartSpeech();
                    }
                });
                media.setOnCompletionListener(finished -> {
                    if (player != finished || attempt != audioGeneration || !isCurrentSmartOffer(id)) return;
                    stopSpeechPlayback(); startSmartListening();
                });
                media.setOnErrorListener((failed, what, extra) -> {
                    if (player == failed && attempt == audioGeneration && isCurrentSmartOffer(id)) {
                        stopSpeechPlayback(); startSmartListening();
                    }
                    return true;
                });
                media.prepareAsync();
            } catch (Exception error) { stopSpeechPlayback(); startSmartListening(); }
        }, error -> {
            if (attempt != audioGeneration || !isCurrentSmartOffer(id)) return;
            stopSpeechPlayback(); startSmartListening();
        });
    }

    private boolean isSmartNarrating() { return smartDialog != null && (audioPending || player != null || (isRecorded() && recordedSpeech.busy())); }

    private void showSmartNarrating() {
        if (smartOffer != null && !smartSubmitting && smartPriceDialog == null) {
            RecordedPlaybackQueue.Item speaking = isRecorded() ? recordedSpeech.activeItem() : null;
            boolean other = speaking != null && !speaking.id.equals(ConnectionIdentity.clean(smartOffer.optString("utterance_id")));
            setSmartVoiceState(other ? "Озвучиваю предыдущий ответ" : "Озвучиваю заказ",
                    other ? "Этот заказ можно выбрать кнопкой" : "После озвучки можно ответить голосом", false);
        }
    }

    /** Narration starts independently of capture. Recognition opens only after playback finishes. */
    private void tryStartSmartSpeech() {
        MediaPlayer prepared = smartPreparedAudio;
        if (prepared == null || prepared != player || smartOffer == null || smartSubmitting || smartPriceDialog != null
                || !isCurrentSmartOffer(smartOffer.optString("id"))) return;
        smartPreparedAudio = null; audioPending = false;
        try { prepared.start(); showSmartNarrating(); }
        catch (Exception error) { stopSpeechPlayback(); startSmartListening(); }
    }

    private void showSmartListeningReady() {
        if (smartOffer == null || smartSubmitting || smartPriceDialog != null) return;
        if (isSmartNarrating()) { showSmartNarrating(); return; }
        if (!voiceEnabled || checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED)
            setSmartVoiceState("Микрофон выключен", "Выберите действие кнопкой", false);
        else if (voice.isMicrophoneBlocked())
            setSmartVoiceState("Микрофон недоступен", "Освободите микрофон. Пока доступны кнопки.", false);
        else if (voice.isReplyFor(isRecorded() ? recordedReplyId : smartOffer.optString("id")) && voice.isMicrophoneReady())
            setSmartVoiceState("Слушаю вас", smartHeardText.isEmpty() ? "Произнесите запрос" : "Вы говорите: «" + smartHeardText + "»", true);
        else if (isRecorded() && !ConnectionIdentity.clean(smartOffer.optString("reply_context_id")).isEmpty()
                && recordedPopupReplyDeadline() > api.serverNow())
            setSmartVoiceState("Готовим голосовой канал", "Скажите «Бери», «Ставь 200» или «Пропустить»", false);
        else if (isRecorded()) setSmartVoiceState("Эй, драйви", "Скажите «Эй, драйви» или нажмите кнопку", false);
    }

    private String recordedPopupReplyContext() {
        if (!canShowSmartOffer(smartOffer) || !session.optString("run_id").equals(smartOffer.optString("run_id"))) return "";
        return RecordedReplyBinding.contextId(smartOffer.optString("reply_context_id"), smartOffer.optString("utterance_id"));
    }

    private double recordedPopupReplyDeadline() {
        if (smartDialog == null || !canShowSmartOffer(smartOffer) || api == null) return 0;
        return RecordedReplyBinding.popupDeadline(session.optString("run_id"), smartOffer.optString("run_id"),
                smartOffer.optDouble("expires_epoch_ms", Double.NaN), api.serverNow(),
                smartDeadline - SystemClock.elapsedRealtime());
    }

    private boolean isCurrentSmartOffer(String id) {
        return canShowSmartOffer(smartOffer) && smartDialog != null && smartOffer.optString("id").equals(id)
                && SystemClock.elapsedRealtime() < smartDeadline;
    }

    private void startSmartListening() {
        if (smartDialog == null || smartOffer == null || smartSubmitting || smartPriceDialog != null || !visible) return;
        if (!canShowSmartOffer(smartOffer)) { closeSmartOffer(); return; }
        if (isRecorded()) { ensureVoiceStarted(false); return; }
        if (isSmartNarrating()) { showSmartNarrating(); return; }
        if (!voiceEnabled || checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            setSmartVoiceState("Микрофон выключен", "Выберите действие кнопкой", false); return;
        }
        if (SystemClock.elapsedRealtime() >= smartDeadline) { closeSmartOffer(); return; }
        if (voice.isReplyFor(smartOffer.optString("id"))) { showSmartListeningReady(); return; }
        voiceBusy = false;
        setSmartVoiceState(voice.isMicrophoneReady() ? "Слушаю вас" : "Готовим голосовой канал",
                "Скажите «Бери», «Ставь 200» или «Пропустить»", voice.isMicrophoneReady());
        voice.startReply(api, smartOffer.optString("id"), smartDeadline);
    }

    private void submitSmartReply(JSONObject reply) {
        if (smartOffer == null || smartSubmitting || !isCurrentSmartOffer(smartOffer.optString("id"))) return;
        if (isRecorded()) {
            String text = reply.optString("text");
            if (text.isEmpty()) text = "bid".equals(reply.optString("action")) ? "Ставь " + reply.optDouble("price") + " рублей"
                    : "skip".equals(reply.optString("action")) ? "Пропусти" : "Бери";
            closeSmartPriceDialog(); smartSubmitting = true; setSmartControlsEnabled(smartActions, false);
            submitRecordedCommand(text, "button", "", smartOffer.optJSONObject("order")); return;
        }
        smartSubmitting = true; stateRevision++;
        closeSmartPriceDialog(); stopSpeechPlayback(); voice.pauseRecognition();
        String id = smartOffer.optString("id"), runId = smartOffer.optString("run_id"); ApiClient client = api;
        final JSONObject offeredOrder = smartOffer.optJSONObject("order");
        String activeId = ConnectionIdentity.clean(session.optString("active_order_id"));
        TripTrace trace = tripTrace("smart_reply", activeId.isEmpty() ? offeredOrder.optString("order_id") : activeId);
        setSmartControlsEnabled(smartActions, false);
        if (smartVoicePanel != null) smartVoicePanel.setState("Запрос принят", smartReplyCaption(reply), SmartVoiceView.State.ACCEPTED);
        actionWork(trace, () -> client.traced(trace).post("/demo/smart-offer/" + id + "/respond", reply), result -> {
            if (client != api || !runId.equals(session.optString("run_id"))) return;
            stateRevision++;
            if ("clarify".equals(result.optString("status"))) {
                if (isCurrentSmartOffer(id)) {
                    smartSubmitting = false; setSmartControlsEnabled(smartActions, true);
                    startSmartListening();
                    setSmartVoiceState("Уточните ответ", result.optString("message", "Скажите «Бери», «Ставь 200» или «Пропустить»."), false);
                }
                return;
            }
            if (smartOffer != null && smartOffer.optString("id").equals(id)) closeSmartOffer();
            if ("accepted".equals(result.optString("status"))) {
                // Feed smart acceptance opens the same locked trip screen as a
                // normal card. A trip-context reply still uses the queued path.
                pendingTripTrace = trace; tripScreenState.beginMutation();
                if (!applyTripSnapshot(result.optJSONObject("trip_snapshot"), runId)) {
                    JSONObject accepted = result.optJSONObject("order");
                    if (accepted == null) accepted = offeredOrder;
                    try { pendingTripOrder = new JSONObject(accepted.toString()); }
                    catch (Exception ignored) { pendingTripOrder = accepted; }
                    String acceptedId = result.optString("order_id", offeredOrder.optString("order_id"));
                    put(pendingTripOrder, "order_id", acceptedId); put(pendingTripOrder, "status", "accepted");
                    put(pendingTripOrder, "offered_price", result.optDouble("accepted_price", offeredOrder.optDouble("offered_price")));
                    put(session, "status", "on_trip"); put(session, "active_order_id", acceptedId);
                    queuedOrder = null; saveTripCache(); render(); refreshTrip();
                }
                resumeVoice(); toast("Заказ принят в демонстрации");
                markTripFrame(trace, "response_shown");
                return;
            }
            if (result.optJSONObject("queued_order") != null) queuedOrder = result.optJSONObject("queued_order");
            synchronizeQueuedSmart();
            saveTripCache(); updateActiveTrip();
            markTripFrame(trace, "response_shown");
            toast("queued".equals(result.optString("status")) ? "Следующий заказ закреплён за вами" : "Заказ пропущен");
            refresh();
        }, error -> {
            if (client != api || !runId.equals(session.optString("run_id")) || !isCurrentSmartOffer(id)) return;
            stateRevision++;
            int status = error instanceof ApiClient.ApiException ? ((ApiClient.ApiException)error).status : 0;
            if (status == 409 || status == 404 || status == 401) {
                closeSmartOffer(); toast(readable(error)); refresh(); return;
            }
            smartSubmitting = false; setSmartControlsEnabled(smartActions, true);
            startSmartListening(); setSmartVoiceState("Не удалось отправить", readable(error), false);
        });
    }

    private String smartReplyCaption(JSONObject reply) {
        String spoken = reply.optString("text").trim();
        if (!spoken.isEmpty()) return spoken;
        String action = reply.optString("action");
        if (action.equals("bid")) return "Ставлю " + money(reply.optDouble("price", Double.NaN));
        if (action.equals("skip")) return "Пропускаю заказ";
        return "Принимаю заказ";
    }

    private void setSmartControlsEnabled(View view, boolean enabled) {
        if (view == null) return;
        view.setEnabled(enabled);
        if (enabled && smartOffer != null && (view.getId() == R.id.smart_ai_propose || view.getId() == R.id.smart_plus30 || view.getId() == R.id.smart_plus50)) {
            JSONObject order = smartOffer.optJSONObject("order");
            double price = order == null ? Double.NaN : view.getId() == R.id.smart_ai_propose
                    ? order.optDouble("ai_recommended_price", Double.NaN) : quickOfferPrice(order, view.getId() == R.id.smart_plus30 ? 30 : 50);
            enable(view, validOfferPrice(price));
        }
        if (view instanceof ViewGroup) for (int i = 0; i < ((ViewGroup)view).getChildCount(); i++)
            setSmartControlsEnabled(((ViewGroup)view).getChildAt(i), enabled);
    }

    private void closeSmartOffer() {
        handler.removeCallbacks(smartTick);
        boolean hadContext = smartOffer != null || smartDialog != null;
        Dialog previous = smartDialog; smartDialog = null; smartOffer = null; smartSubmitting = false;
        closeSmartPriceDialog();
        smartVoicePanel = null; smartTimer = null; smartActions = null; smartMap = null; smartMapStatus = null;
        if (hadContext) {
            if (isRecorded()) { recordedReplyId = ""; recordedReplyDeadline = 0; }
            voiceUiContext = null;
            voice.pauseRecognition(); stopSpeechPlayback();
            if (isRecorded()) {
                recordedSpeech.setNotificationUtterance("");
                recordedSpeech.setNotificationsAllowed(false);
            }
            if (previous != null) previous.dismiss();
            resumeVoice();
        }
    }

    private final class SmartTimer extends View {
        float fraction = 1;
        final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        SmartTimer() { super(MainActivity.this); setContentDescription("Оставшееся время ответа на заказ"); }
        @Override protected void onDraw(Canvas canvas) {
            super.onDraw(canvas); float y = getHeight() / 2f, r = dp(3), inset = dp(4), width = getWidth() - inset * 2;
            paint.setColor(ORDER_CARD); canvas.drawRoundRect(inset, y - r, inset + width, y + r, r, r, paint);
            paint.setColor(ORDER_AI);
            canvas.drawRoundRect(inset, y - r, inset + width * fraction, y + r, r, r, paint);
            canvas.drawCircle(inset + width * fraction, y, dp(4), paint);
        }
    }

    private void render() {
        synchronizeQueuedSmart();
        if (tripScreenState.isLocked()) { renderActiveTrip(); return; }
        activeTripView = null;
        int previousScroll = renderedTab == tab && contentScroll != null ? contentScroll.getScrollY() : 0;
        renderedTab = tab;
        if (drawer != null) { root.removeView(drawer); drawer = null; }
        if (screen != null) root.removeView(screen);
        screen = column();
        root.addView(screen, new FrameLayout.LayoutParams(-1, -1));
        header = row(); header.setPadding(dp(8), dp(3), dp(8), dp(3));
        screen.addView(header, new LinearLayout.LayoutParams(-1, dp(62)));
        header.addView(iconButton("menu", "Открыть профиль", R.id.menu_button, v -> showDrawer()), new LinearLayout.LayoutParams(dp(48), -1));
        if (tab == 0) {
            NotificationSwitch notificationSwitch = new NotificationSwitch(notificationsEnabled());
            notificationSwitch.setId(R.id.status_button); notificationSwitch.setEnabled(connected && !notificationsUpdating && !tripSkipping && !recordedCommandPending);
            notificationSwitch.setAlpha(notificationsUpdating || tripSkipping ? .6f : 1f);
            LinearLayout.LayoutParams statusParams = new LinearLayout.LayoutParams(0, dp(42), 1); statusParams.setMargins(dp(16), 0, dp(16), 0);
            if (recordedSessionFinished()) notificationSwitch.setEnabled(false);
            header.addView(notificationSwitch, statusParams); notificationSwitch.setOnClickListener(v -> toggleNotifications());
        } else {
            TextView title = text(tab == 1 ? "Доходы" : tab == 2 ? (isRecorded() ? "Уведомления" : "Приоритет") : tab == 3 ? "Оплата" : "Район", 24, TEXT, true);
            header.addView(title, new LinearLayout.LayoutParams(0, -2, 1));
        }
        header.addView(iconButton("settings", "Настройки демонстрации", R.id.settings_button, v -> showSettings()), new LinearLayout.LayoutParams(dp(48), -1));
        demoStatus = text(connected ? "ДЕМО  •  " + compactDate(session.optString("simulated_at")) + "  •  район " + session.optString("zone", "—") : "ДЕМО  •  " + (refreshing ? "Подключение…" : "Нет соединения"), 11, connected ? MUTED : ROSE, false);
        demoStatus.setId(R.id.demo_status); demoStatus.setPadding(dp(16), dp(2), dp(8), dp(8));
        screen.addView(demoStatus);
        mainVoiceIndicator = new VoiceIndicator(false);
        microphoneStatus = mainVoiceIndicator.status; microphoneStatus.setId(R.id.voice_status);
        mainVoiceIndicator.setOnClickListener(v -> { if (requireConnection()) showAssistant(null); });
        LinearLayout.LayoutParams voiceParams = new LinearLayout.LayoutParams(-1, -2);
        voiceParams.setMargins(dp(10), 0, dp(10), dp(8));
        screen.addView(mainVoiceIndicator, voiceParams); updateVoiceViews();
        bodyFrame = new FrameLayout(this); screen.addView(bodyFrame, new LinearLayout.LayoutParams(-1, 0, 1));
        ScrollView scroll = new ScrollView(this); contentScroll = scroll; scroll.setFillViewport(true); scroll.setClipToPadding(false);
        content = column(); content.setId(R.id.orders_list); content.setPadding(dp(10), dp(2), dp(10), dp(16));
        scroll.addView(content); bodyFrame.addView(scroll, new FrameLayout.LayoutParams(-1, -1));
        if (!connected) disconnected();
        else if (tab == 0) showOrders();
        else if (tab == 1) showIncome();
        else if (tab == 4) showDistrict();
        else if (tab == 2 && isRecorded()) showRecordedNotifications();
        else placeholder(tab == 2 ? "Приоритет" : "Оплата", "Этот раздел показан для знакомства с интерфейсом. В демонстрации он не подключён.");
        bottom = row(); bottom.setBackgroundColor(BG); bottom.setElevation(dp(5));
        screen.addView(bottom, new LinearLayout.LayoutParams(-1, dp(68)));
        nav("orders", "Заказы", 0, R.id.orders_tab); nav("income", "Доходы", 1, R.id.income_tab);
        nav("star", isRecorded() ? "Уведомления" : "Приоритет", 2, R.id.priority_tab); nav("wallet", "Оплата", 3, R.id.payment_tab);
        nav("pin", "Район", 4, R.id.district_tab);
        if (previousScroll > 0) scroll.post(() -> scroll.scrollTo(0, previousScroll));
    }

    private static JSONObject acceptedOrder(JSONArray items) {
        if (items != null) for (int i = 0; i < items.length(); i++) {
            JSONObject item = items.optJSONObject(i);
            if (item != null && "accepted".equals(item.optString("status"))) return item;
        }
        return null;
    }

    private JSONObject currentTripOrder() {
        if (isRecorded()) return recordedActiveOrder;
        JSONObject active = acceptedOrder(orders);
        return active == null ? pendingTripOrder : active;
    }

    private void saveTripCache() {
        if (isRecorded()) return;
        JSONObject active = currentTripOrder();
        SharedPreferences.Editor edit = preferences.edit();
        if (tripScreenState.isLocked() && active != null && "accepted".equals(active.optString("status"))) {
            edit.putString("trip_cache_server", preferences.getString("server", ""))
                    .putString("trip_cache_driver", preferences.getString("driver", ""))
                    .putString("trip_cache_order", active.toString()).putString("trip_cache_session", session.toString())
                    .putString("trip_cache_next", queuedOrder == null ? "" : queuedOrder.toString());
        } else if (!tripScreenState.isPending()) {
            edit.remove("trip_cache_order").remove("trip_cache_session").remove("trip_cache_next");
        }
        edit.apply();
    }

    private void restoreTripCache() {
        if (!preferences.getString("server", "").equals(preferences.getString("trip_cache_server", ""))
                || !preferences.getString("driver", "").equals(preferences.getString("trip_cache_driver", ""))) return;
        try {
            JSONObject cached = new JSONObject(preferences.getString("trip_cache_order", ""));
            JSONObject cachedSession = new JSONObject(preferences.getString("trip_cache_session", ""));
            if ("recorded_shift".equals(cachedSession.optString("mode"))) return;
            if (!"accepted".equals(cached.optString("status"))
                    || !cached.optString("order_id").equals(cachedSession.optString("active_order_id"))) return;
            orders = new JSONArray().put(cached); session = cachedSession;
            ordersSimulatedAt = session.optString("simulated_at");
            String next = preferences.getString("trip_cache_next", "");
            if (!next.isEmpty()) queuedOrder = new JSONObject(next);
        } catch (Exception ignored) { /* A fresh server snapshot remains authoritative. */ }
    }

    private JSONObject nextTripOrder() {
        JSONObject active = currentTripOrder();
        if (!tripScreenState.isLocked() || active == null || queuedOrder == null
                || !"queued".equals(queuedOrder.optString("status"))
                || !active.optString("order_id").equals(queuedOrder.optString("queue_after_order_id"))) return null;
        return queuedOrder;
    }

    private void renderActiveTrip() {
        if (drawer != null) { root.removeView(drawer); drawer = null; }
        if (activeTripView == null || screen != activeTripView) {
            if (screen != null) root.removeView(screen);
            tab = 0; renderedTab = -1; contentScroll = null; content = null; bottom = null;
            mainVoiceIndicator = new VoiceIndicator(false);
            microphoneStatus = mainVoiceIndicator.status; microphoneStatus.setId(R.id.voice_status);
            activeTripView = new ActiveTripView(this, mainVoiceIndicator, new ActiveTripView.Listener() {
                @Override public void onComplete() { complete(currentTripOrder()); }
                @Override public void onSkip() { skipToSmartOffer(currentTripOrder()); }
                @Override public void onNextOrder() {
                    JSONObject next = nextTripOrder(); if (next != null) showOrderDetails(next.optString("order_id"), true);
                }
                @Override public void onRetry() { refresh(); }
                @Override public void onConnectionSettings() { showConnection(true); }
                @Override public void onMapRetry() { loadCityMap(true); }
                @Override public void onAssistant() { if (requireConnection()) showAssistant(currentTripOrder()); }
            });
            screen = activeTripView;
            root.addView(screen, new FrameLayout.LayoutParams(-1, -1));
        }
        updateActiveTrip(); updateVoiceViews();
        synchronizeQueuedSmart();
    }

    private void updateActiveTrip() {
        if (activeTripView == null) return;
        JSONObject active = currentTripOrder();
        boolean pending = tripScreenState.isPending();
        activeTripView.update(active, session, nextTripOrder() != null,
                connected && !pending && active != null, tripSkipping || pending || recordedCommandPending, errorText,
                active == null ? "—" : orderAge(active));
        activeTripView.updateMap(mapClient == api ? mapLayout : null, mapError);
    }

    private void nav(String icon, String title, int index, int id) {
        LinearLayout item = column(); item.setGravity(Gravity.CENTER); item.setId(id); item.setContentDescription(title);
        item.setFocusable(true); item.setSelected(tab == index);
        LinearLayout.LayoutParams iconParams = new LinearLayout.LayoutParams(dp(25), dp(25));
        iconParams.gravity = Gravity.CENTER_HORIZONTAL;
        item.addView(new Icon(icon, tab == index ? CYAN : MUTED), iconParams);
        TextView label = text(title, 10, tab == index ? CYAN : MUTED, tab == index);
        label.setPadding(0, dp(4), 0, 0); label.setGravity(Gravity.CENTER);
        label.setTextAlignment(View.TEXT_ALIGNMENT_CENTER); label.setMaxLines(1);
        item.addView(label, new LinearLayout.LayoutParams(-1, -2));
        bottom.addView(item, new LinearLayout.LayoutParams(0, -1, 1)); item.setOnClickListener(v -> { tab = index; render(); });
    }

    private void disconnected() {
        LinearLayout panel = card(content);
        panel.addView(text(refreshing ? "Подключаемся к серверу" : "Сервер пока недоступен", 22, TEXT, true));
        paragraph(panel, errorText.isEmpty() ? "Подключите этот телефон к компьютеру с моделью, чтобы увидеть заказы и получить рекомендации." : errorText, MUTED);
        TextView retry = button("Повторить", CYAN, CARD, v -> { if (api == null) showConnection(false); else refresh(); });
        retry.setId(R.id.refresh_button); panel.addView(retry);
        panel.addView(button("Настроить подключение", SURFACE, TEXT, v -> showConnection(true)));
    }
    private void placeholder(String title, String description) {
        LinearLayout panel = card(content); panel.addView(text(title, 22, TEXT, true)); paragraph(panel, description, MUTED);
    }

    private void showOrders() {
        if (isRecorded()) {
            TextView notices = button("Уведомления из записи: " + recordedNotifications.length(), SURFACE, TEXT,
                    v -> { tab = 2; render(); });
            content.addView(notices); space(content, 8);
        }
        int availableCount = 0;
        for (int i = 0; i < orders.length(); i++) {
            JSONObject order = orders.optJSONObject(i); if (order == null) continue;
            if ("open".equals(order.optString("status", "open"))) availableCount++;
        }
        LinearLayout label = row(); label.setPadding(dp(4), dp(6), dp(4), dp(10));
        label.addView(text("Доступные заказы", 15, MUTED, false), new LinearLayout.LayoutParams(0, -2, 1));
        TextView count = text(String.valueOf(availableCount), 15, CYAN, true);
        count.setId(R.id.orders_count); count.setContentDescription("Ожидают водителя: " + availableCount); label.addView(count);
        View refresh = iconButton("refresh", "Обновить заказы", R.id.refresh_button, v -> refresh()); label.addView(refresh, new LinearLayout.LayoutParams(dp(42), dp(36))); content.addView(label);
        TextView sorting = text(isRecorded() ? "Лента из записи · порядок и состав из CSV" : "По расстоянию до точки А · оценка между районами по CSV", 12, MUTED, false);
        sorting.setId(R.id.orders_sort); sorting.setPadding(dp(4), 0, dp(4), dp(10)); content.addView(sorting);
        LinearLayout available = column(); available.setId(R.id.available_orders); content.addView(available);
        if (availableCount == 0) {
            if (recordedSessionFinished()) {
                placeholder("Сессия симуляции завершена", "Подключение сохранено. Выберите и запустите новую запись в панели сервера."); return;
            }
            placeholder("Пока нет заказов", "Помощник подскажет район ожидания или подходящее время для смены."); return;
        }
        for (int i = 0; i < orders.length(); i++) {
            JSONObject order = orders.optJSONObject(i);
            if (order != null && "open".equals(order.optString("status", "open"))) orderCard(available, order);
        }
    }
    private void showRecordedNotifications() {
        paragraph(content, "Текущие уведомления из CSV, включая невыгодные. Исчезают по времени исходной записи.", MUTED);
        if (recordedNotifications.length() == 0) { placeholder("Нет уведомлений", "Ожидаем следующий сигнал из записи."); return; }
        for (int i = 0; i < recordedNotifications.length(); i++) {
            JSONObject notice = recordedNotifications.optJSONObject(i);
            JSONObject order = notice == null ? null : notice.optJSONObject("order");
            if (order == null) continue;
            String notificationId = notice.optString("id");
            paragraph(content, time(notice.optString("sent_ts")) + " · осталось "
                    + Math.max(0, (int)Math.ceil(notice.optDouble("remaining_seconds"))) + " сек.", MUTED);
            orderCard(content, order);
            content.getChildAt(content.getChildCount() - 1).setOnClickListener(v -> {
                showOrderDetails(order.optString("order_id"));
                detailRecordedNotification = notificationId; updateOrderDetails();
            });
        }
    }
    private void orderCard(LinearLayout parent, JSONObject order) {
        LinearLayout card = row(); card.setGravity(Gravity.TOP);
        card.setPadding(dp(9), dp(12), dp(5), dp(12)); card.setBackground(background(ORDER_CARD, 13, 0));
        LinearLayout.LayoutParams cardParams = new LinearLayout.LayoutParams(-1, -2);
        cardParams.bottomMargin = dp(10); parent.addView(card, cardParams);
        card.setContentDescription("Заказ " + order.optString("order_id") + ". Нажмите, чтобы открыть подробности и карту");
        card.setId(R.id.order_card);
        card.setClickable(true); card.setFocusable(true);
        card.setOnClickListener(v -> showOrderDetails(order.optString("order_id")));
        boolean accepted = "accepted".equals(order.optString("status"));
        LinearLayout person = column(); person.setGravity(Gravity.CENTER_HORIZONTAL);
        card.addView(person, new LinearLayout.LayoutParams(dp(72), -2));
        person.addView(new PassengerAvatar(), new LinearLayout.LayoutParams(dp(58), dp(58)));
        boolean hasPassenger = order.has("passenger_id") && !order.isNull("passenger_id") && !order.optString("passenger_id").trim().isEmpty();
        String identity = hasPassenger ? order.optString("passenger_id") : order.optString("source_order_id", order.optString("order_id"));
        if (identity.isEmpty() || identity.equals("null")) identity = order.optString("order_id", "—");
        TextView identifier = text("№ " + identity, 12, TEXT, false);
        identifier.setGravity(Gravity.CENTER); identifier.setPadding(0, dp(7), 0, dp(4));
        identifier.setContentDescription((hasPassenger ? "Номер пассажира " : "Номер заказа из CSV ") + identity);
        person.addView(identifier, new LinearLayout.LayoutParams(-1, -2));
        TextView stars = text("★★★★★", 13, ORDER_STARS, false); stars.setGravity(Gravity.CENTER);
        stars.setContentDescription("Демонстрационный рейтинг: 5 из 5"); person.addView(stars);
        TextView rating = text("5,0", 12, ORDER_STARS, true); rating.setGravity(Gravity.CENTER);
        rating.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO); person.addView(rating);
        String age = orderAge(order);
        TextView ageView = text(age, 12, MUTED, false); ageView.setGravity(Gravity.CENTER);
        ageView.setPadding(0, dp(6), 0, 0); ageView.setContentDescription("Возраст заказа по времени симуляции: " + age);
        person.addView(ageView, new LinearLayout.LayoutParams(-1, -2));

        LinearLayout details = column(); details.setPadding(dp(10), 0, dp(3), 0);
        card.addView(details, new LinearLayout.LayoutParams(0, -2, 1));
        LinearLayout routeHeader = row(); routeHeader.setGravity(Gravity.TOP);
        float screenDp = getResources().getDisplayMetrics().widthPixels / getResources().getDisplayMetrics().density;
        boolean stackedHeader = screenDp < 340 || getResources().getConfiguration().fontScale > 1.3f;
        if (stackedHeader) routeHeader.setOrientation(LinearLayout.VERTICAL);
        TextView pickupAddress = text(order.optString("from_label", "Район " + order.optString("from_zone")), 17, TEXT, true);
        pickupAddress.setContentDescription("Точка А: " + pickupAddress.getText()); pickupAddress.setLineSpacing(dp(2), 1);
        routeHeader.addView(pickupAddress, new LinearLayout.LayoutParams(stackedHeader ? -1 : 0, -2, stackedHeader ? 0 : 1));
        LinearLayout badges = orderBadges(order);
        if (badges.getChildCount() > 0) {
            LinearLayout.LayoutParams badgeParams = new LinearLayout.LayoutParams(-2, -2);
            badgeParams.gravity = stackedHeader ? Gravity.END : Gravity.TOP;
            badgeParams.leftMargin = stackedHeader ? 0 : dp(6); badgeParams.topMargin = stackedHeader ? dp(6) : 0;
            routeHeader.addView(badges, badgeParams);
        }
        details.addView(routeHeader, new LinearLayout.LayoutParams(-1, -2));
        TextView dropoffAddress = text(order.optString("to_label", "Район " + order.optString("to_zone")), 16, TEXT, false);
        dropoffAddress.setPadding(0, dp(6), 0, 0); dropoffAddress.setLineSpacing(dp(2), 1);
        dropoffAddress.setContentDescription("Точка Б: " + dropoffAddress.getText()); details.addView(dropoffAddress, new LinearLayout.LayoutParams(-1, -2));
        String comment = order.optString("comment");
        if (!comment.isEmpty()) {
            TextView note = text(comment, 14, TEXT, false); note.setPadding(0, dp(7), 0, 0); note.setLineSpacing(dp(2), 1);
            details.addView(note, new LinearLayout.LayoutParams(-1, -2));
        }
        LinearLayout fare = row(); fare.setPadding(0, dp(10), 0, 0);
        String price = money(order.optDouble("offered_price"));
        TextView amount = text(price, 26, ORDER_FARE, true);
        SpannableString fareText = new SpannableString(price);
        int ruble = price.indexOf('₽');
        if (ruble >= 0) fareText.setSpan(new ForegroundColorSpan(Color.WHITE), ruble, ruble + 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
        amount.setText(fareText); amount.setContentDescription((accepted ? "Принятая цена " : "Цена пассажира ") + price);
        fare.addView(amount, new LinearLayout.LayoutParams(-2, -2));
        double pickupKm = order.optDouble("pickup_km", Double.NaN);
        TextView pickup = text(Double.isFinite(pickupKm) ? "≈ " + number(pickupKm, 1) + " км" : "— км", 14, MUTED, false);
        pickup.setId(R.id.order_pickup);
        pickup.setContentDescription(Double.isFinite(pickupKm) ? "До подачи примерно " + number(pickupKm, 1) + " километра" : "Расстояние до подачи неизвестно");
        boolean stackedFare = screenDp < 360 || getResources().getConfiguration().fontScale > 1.15f || price.length() > 10;
        if (stackedFare) { fare.setOrientation(LinearLayout.VERTICAL); fare.setGravity(Gravity.START); pickup.setPadding(0, dp(3), 0, 0); }
        else pickup.setPadding(dp(10), 0, 0, 0);
        fare.addView(pickup, new LinearLayout.LayoutParams(stackedFare ? -1 : 0, -2, stackedFare ? 0 : 1));
        details.addView(fare);
        Icon more = new Icon("more", ORDER_DOTS);
        LinearLayout.LayoutParams moreParams = new LinearLayout.LayoutParams(dp(16), dp(30)); moreParams.gravity = Gravity.CENTER_VERTICAL;
        card.addView(more, moreParams);
    }

    private LinearLayout orderBadges(JSONObject order) {
        LinearLayout badges = column(); badges.setGravity(Gravity.END);
        String[] labels = SmartOfferPolicy.badges(order.optString("status"),
                SmartOfferPolicy.profitable(order.opt("profitable")), order.optBoolean("is_smart_notification"));
        for (String label : labels) {
            boolean smart = "Смарт".equals(label);
            int color = smart ? ORDER_AI : "В поездке".equals(label) ? BUSY_SWITCH : FREE_SWITCH;
            TextView badge = text(label, 11, CARD, true);
            badge.setPadding(dp(8), dp(5), dp(8), dp(5)); badge.setBackground(background(color, 6, 0));
            badge.setContentDescription(smart ? "Заказ из смарт-уведомления" : label);
            LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(-2, -2);
            if (badges.getChildCount() > 0) params.topMargin = dp(4);
            badges.addView(badge, params);
        }
        return badges;
    }

    /** Displayed age comes from the shared simulation clock, never from the phone clock. */
    private String orderAge(JSONObject order) {
        return orderAge(order, ordersSimulatedAt);
    }

    private String orderAge(JSONObject order, String simulatedAt) {
        String created = order.optString("created_ts");
        if ((created.isEmpty() || created.equals("null")) && "csv_timeline".equals(order.optString("source_kind")))
            created = order.optString("source_created_ts");
        try {
            LocalDateTime start = LocalDateTime.parse(created.replace(' ', 'T'), DateTimeFormatter.ISO_DATE_TIME);
            LocalDateTime now = LocalDateTime.parse(simulatedAt.replace(' ', 'T'), DateTimeFormatter.ISO_DATE_TIME);
            long seconds = Math.max(0, java.time.Duration.between(start, now).getSeconds());
            if (seconds < 60) return seconds + " сек.";
            if (seconds < 3600) return (seconds / 60) + " мин.";
            if (seconds < 86400) return (seconds / 3600) + " ч " + (seconds % 3600 / 60) + " мин.";
            return (seconds / 86400) + " д " + (seconds % 86400 / 3600) + " ч";
        } catch (Exception ignored) { return "—"; }
    }

    /** Neutral vector avatar for demonstration: no invented passenger photograph. */
    private final class PassengerAvatar extends View {
        private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        PassengerAvatar() { super(MainActivity.this); setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO); }
        @Override protected void onDraw(Canvas canvas) {
            super.onDraw(canvas);
            float cx = getWidth() / 2f, cy = getHeight() / 2f, radius = Math.min(cx, cy);
            paint.setColor(Color.rgb(133,151,166)); canvas.drawCircle(cx, cy, radius, paint);
            canvas.save(); Path circle = new Path(); circle.addCircle(cx, cy, radius - dp(1), Path.Direction.CW); canvas.clipPath(circle);
            paint.setColor(Color.rgb(211,222,230));
            canvas.drawCircle(cx, cy - radius * .25f, radius * .30f, paint);
            canvas.drawOval(cx - radius * .66f, cy + radius * .12f, cx + radius * .66f, cy + radius * 1.24f, paint);
            canvas.restore();
        }
    }

    private void showOrderDetails(String orderId) {
        showOrderDetails(orderId, false);
    }

    private void showOrderDetails(String orderId, boolean queued) {
        detailRecordedNotification = "";
        if (queued) {
            JSONObject next = nextTripOrder();
            if (next == null || !next.optString("order_id").equals(orderId)) return;
        } else {
            if (tripScreenState.isLocked()) { render(); return; }
            if (!requireConnection() || findOrder(orderId) == null) return;
        }
        closeOrderDetails(); dismissSheet(); stopSpeechPlayback();
        if (!isRecorded()) voiceUiContext = null;
        detailQueued = queued;
        detailOrderId = orderId; detailRunId = session.optString("run_id"); selectedOrder = orderId;
        Dialog dialog = new Dialog(this); dialog.requestWindowFeature(Window.FEATURE_NO_TITLE);
        orderDetailsDialog = dialog;
        LinearLayout wrapper = column(); wrapper.setId(R.id.order_details);
        wrapper.setBackground(background(BG, 20, 0)); wrapper.setClipToOutline(true);
        detailScroll = new ScrollView(this); detailScroll.setId(R.id.order_details_scroll); detailScroll.setFillViewport(true);
        detailContent = column(); detailScroll.addView(detailContent);
        wrapper.addView(detailScroll, new LinearLayout.LayoutParams(-1, 0, 1));
        detailActions = column(); detailActions.setId(R.id.order_details_actions);
        detailActions.setPadding(dp(16), dp(14), dp(16), dp(12)); wrapper.addView(detailActions);
        dialog.setContentView(wrapper);
        Window window = dialog.getWindow();
        if (window != null) {
            window.setBackgroundDrawableResource(android.R.color.transparent); window.setGravity(Gravity.BOTTOM);
            window.addFlags(WindowManager.LayoutParams.FLAG_DIM_BEHIND); window.setDimAmount(.6f);
            window.setWindowAnimations(R.style.OrderSheetAnimation);
            window.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);
        }
        dialog.setOnDismissListener(d -> {
            if (orderDetailsDialog != dialog) return;
            cancelQueuedDetailsClose();
            orderDetailsDialog = null; detailQueued = false; detailOrderId = ""; detailRunId = ""; detailContent = null; detailScroll = null; detailActions = null; detailMap = null;
            resumeVoice();
        });
        dialog.show();
        if (window != null) window.setLayout(Math.min(getResources().getDisplayMetrics().widthPixels - dp(12), dp(652)),
                (int)(getResources().getDisplayMetrics().heightPixels * .93));
        updateOrderDetails(); loadCityMap(true); resumeVoice();
        if (queued) {
            final ApiClient client = api;
            final String run = detailRunId;
            queuedDetailsClose = () -> {
                if (orderDetailsDialog == dialog && detailQueued && api == client && run.equals(session.optString("run_id")))
                    closeOrderDetails();
            };
            handler.postDelayed(queuedDetailsClose, 8000);
        }
    }

    private void cancelQueuedDetailsClose() {
        if (queuedDetailsClose != null) handler.removeCallbacks(queuedDetailsClose);
        queuedDetailsClose = null;
    }

    private void closeOrderDetails() {
        cancelQueuedDetailsClose();
        Dialog dialog = orderDetailsDialog;
        orderDetailsDialog = null; detailQueued = false; detailOrderId = ""; detailRunId = ""; detailRecordedNotification = "";
        detailContent = null; detailScroll = null; detailActions = null; detailMap = null;
        if (dialog != null) { dialog.dismiss(); resumeVoice(); }
    }

    /** Geometry belongs to the paired server; driver/order markers always use the current session. */
    private void loadCityMap(boolean retry) {
        if (api == null || !connected) return;
        if (mapClient != api) { mapClient = api; mapLayout = null; mapLoading = false; mapError = ""; }
        if (mapLoading || mapLayout != null || (!retry && !mapError.isEmpty())) return;
        mapLoading = true; mapError = ""; ApiClient client = api;
        work(() -> client.get("/demo/map"), result -> {
            if (client != api || mapClient != client) return;
            mapLoading = false; mapLayout = result; updateOrderDetails(); updateSmartMap(); updateActiveTrip();
        }, error -> {
            if (client != api || mapClient != client) return;
            mapLoading = false; mapError = "Не удалось загрузить карту. " + readable(error); updateOrderDetails(); updateSmartMap(); updateActiveTrip();
        });
    }

    private JSONObject currentDetailOrder() {
        if (detailQueued) return nextTripOrder();
        if (isRecorded() && !detailRecordedNotification.isEmpty()) {
            for (int i = 0; i < recordedNotifications.length(); i++) {
                JSONObject notice = recordedNotifications.optJSONObject(i);
                if (notice != null && detailRecordedNotification.equals(notice.optString("id"))) return notice.optJSONObject("order");
            }
            return null;
        }
        return findOrder(detailOrderId);
    }

    private void updateOrderDetails() {
        if (orderDetailsDialog == null || detailContent == null) return;
        JSONObject order = currentDetailOrder();
        if (order == null || !order.optString("order_id").equals(detailOrderId) || !detailRunId.equals(session.optString("run_id"))) {
            if (orderDialog != null) orderDialog.dismiss();
            closeOrderDetails(); return;
        }
        final int scrollY = detailScroll.getScrollY();
        LinearLayout panel = detailContent; panel.removeAllViews(); detailActions.removeAllViews();
        boolean accepted = "accepted".equals(order.optString("status"));
        if (detailMap == null) detailMap = new OrderMapView(this);
        OrderMapView map = detailMap; map.setId(R.id.order_details_map);
        map.setData(mapClient == api ? mapLayout : null, session.optString("zone"), order.optString("from_zone"), order.optString("to_zone"));
        if (map.getParent() instanceof ViewGroup) ((ViewGroup)map.getParent()).removeView(map);
        FrameLayout mapFrame = new FrameLayout(this); mapFrame.setMinimumHeight(dp(240));
        // Fill short viewports with the map; preserve its natural minimum when long text scrolls.
        panel.addView(mapFrame, new LinearLayout.LayoutParams(-1, 0, 1));
        mapFrame.addView(map, new FrameLayout.LayoutParams(-1, -1));
        TextView title = text("Заказ", 27, TEXT, true); title.setGravity(Gravity.CENTER); title.setPadding(0, dp(8), 0, dp(8));
        mapFrame.addView(title, new FrameLayout.LayoutParams(-1, dp(52), Gravity.TOP));
        if (mapLayout == null || mapClient != api) {
            TextView status = text(mapError.isEmpty() ? "Загружаем карту…" : "Карта недоступна · повторить", 12, TEXT, false);
            status.setPadding(dp(10), dp(6), dp(10), dp(6)); status.setGravity(Gravity.CENTER); status.setBackground(background(ORDER_CARD, 8, 0));
            FrameLayout.LayoutParams statusParams = new FrameLayout.LayoutParams(-2, -2, Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL);
            statusParams.bottomMargin = dp(8); mapFrame.addView(status, statusParams);
            if (!mapError.isEmpty()) { status.setContentDescription(mapError + ". Повторить загрузку карты"); status.setOnClickListener(v -> loadCityMap(true)); }
        }
        appendOrderSummary(panel, order, accepted || detailQueued, false);
        if (detailQueued) {
            TextView note = text("Следующий заказ закреплён за вами. Подача начнётся после текущей поездки.", 14, TEXT, false);
            note.setPadding(0, 0, 0, dp(8)); detailActions.addView(note);
        } else {
            boolean available = connected && orderUnavailableReason(order, true).isEmpty();
            LinearLayout bids = row(); bids.setGravity(Gravity.CENTER_VERTICAL); detailActions.addView(bids);
            double plus30Price = quickOfferPrice(order, 30), plus50Price = quickOfferPrice(order, 50);
            TextView plus30 = detailBidButton(money(plus30Price), FREE_SWITCH, R.id.order_actions_plus30,
                    "Предложить " + money(plus30Price) + ": цена пассажира плюс 30 рублей", v -> acceptQuickBid(30));
            TextView plus50 = detailBidButton(money(plus50Price), FREE_SWITCH, R.id.order_actions_plus50,
                    "Предложить " + money(plus50Price) + ": цена пассажира плюс 50 рублей", v -> acceptQuickBid(50));
            enable(plus30, available && validOfferPrice(plus30Price)); enable(plus50, available && validOfferPrice(plus50Price));
            addDetailBid(bids, plus30, 0); addDetailBid(bids, plus50, 1);
            double aiPrice = order.optDouble("ai_recommended_price", Double.NaN);
            TextView propose = detailBidButton(money(aiPrice), ORDER_AI, R.id.order_actions_ai_propose,
                    validOfferPrice(aiPrice) ? "Предложить ставку AI " + money(aiPrice) : "Ставка AI недоступна",
                    v -> { JSONObject latest = currentDetailOrder(); if (latest != null) acceptOrder(latest, latest.optDouble("ai_recommended_price", Double.NaN)); });
            enable(propose, available && validOfferPrice(aiPrice)); addDetailBid(bids, propose, 2);
            FrameLayout custom = new FrameLayout(this); custom.setBackground(background(FREE_SWITCH, 14, 0));
            custom.setId(R.id.order_actions_custom); custom.setContentDescription("Предложить свою цену"); custom.setFocusable(true);
            custom.addView(new Icon("edit", CARD), new FrameLayout.LayoutParams(dp(26), dp(26), Gravity.CENTER));
            custom.setOnClickListener(v -> proposePrice(currentDetailOrder())); enable(custom, available); addDetailBid(bids, custom, 3);
            TextView accept = detailActionButton("Принять за " + money(order.optDouble("offered_price")), FREE_SWITCH, CARD,
                    v -> acceptOrder(currentDetailOrder(), null));
            accept.setId(R.id.order_actions_accept); enable(accept, available); addDetailAction(accept);
            if (!available) accept.setContentDescription("Принятие недоступно: " + (connected ? orderUnavailableReason(order, true) : "Нет соединения с сервером"));
        }
        TextView close = detailActionButton("Закрыть", ORDER_CARD, TEXT, v -> closeOrderDetails());
        close.setId(R.id.order_details_close); addDetailAction(close);
        final ScrollView scroll = detailScroll;
        scroll.post(() -> { if (scroll == detailScroll) scroll.scrollTo(0, scrollY); });
    }

    private void enable(View view, boolean enabled) { view.setEnabled(enabled); view.setAlpha(enabled ? 1f : .45f); }

    private void appendOrderSummary(LinearLayout panel, JSONObject order, boolean accepted, boolean smart) {
        LinearLayout summary = column(); summary.setId(smart ? R.id.smart_summary : R.id.order_details_summary);
        summary.setBackgroundColor(ORDER_CARD); summary.setPadding(dp(12), dp(14), dp(14), dp(16));
        panel.addView(summary, new LinearLayout.LayoutParams(-1, -2));
        LinearLayout identityAndRoute = row(); identityAndRoute.setGravity(Gravity.TOP); summary.addView(identityAndRoute);
        LinearLayout person = column(); person.setGravity(Gravity.CENTER_HORIZONTAL);
        identityAndRoute.addView(person, new LinearLayout.LayoutParams(dp(72), -2));
        person.addView(new PassengerAvatar(), new LinearLayout.LayoutParams(dp(60), dp(60)));
        boolean hasPassenger = order.has("passenger_id") && !order.isNull("passenger_id") && !order.optString("passenger_id").trim().isEmpty();
        String identity = hasPassenger ? order.optString("passenger_id") : order.optString("source_order_id", order.optString("order_id"));
        if (identity.isEmpty() || identity.equals("null")) identity = order.optString("order_id", "—");
        TextView identifier = text("№ " + identity, 12, TEXT, false); identifier.setGravity(Gravity.CENTER); identifier.setPadding(0, dp(6), 0, dp(4));
        identifier.setContentDescription((hasPassenger ? "Номер пассажира " : "Номер заказа из CSV ") + identity);
        person.addView(identifier, new LinearLayout.LayoutParams(-1, -2));
        TextView stars = text("★★★★★", 13, ORDER_STARS, false); stars.setGravity(Gravity.CENTER);
        stars.setContentDescription("Демонстрационный рейтинг: 5 из 5"); person.addView(stars);
        TextView age = text(orderAge(order, smart ? session.optString("simulated_at") : ordersSimulatedAt), 12, MUTED, false); age.setPadding(0, dp(6), 0, 0); age.setGravity(Gravity.CENTER);
        age.setContentDescription("Возраст заказа по времени симуляции: " + orderAge(order, smart ? session.optString("simulated_at") : ordersSimulatedAt)); person.addView(age, new LinearLayout.LayoutParams(-1, -2));
        LinearLayout routeInfo = column(); routeInfo.setPadding(dp(10), 0, 0, 0);
        identityAndRoute.addView(routeInfo, new LinearLayout.LayoutParams(0, -2, 1));
        detailRoute(routeInfo, "А", order.optString("from_label", "Район " + order.optString("from_zone")), ORDER_AI, true);
        detailRoute(routeInfo, "Б", order.optString("to_label", "Район " + order.optString("to_zone")), FREE_SWITCH, false);
        LinearLayout priceRow = row(); priceRow.setPadding(0, dp(8), 0, 0); routeInfo.addView(priceRow);
        String price = money(order.optDouble("offered_price"));
        TextView amount = text(price, 28, ORDER_FARE, true); amount.setMaxLines(1);
        amount.setAutoSizeTextTypeUniformWithConfiguration(14, 28, 1, TypedValue.COMPLEX_UNIT_SP);
        SpannableString fare = new SpannableString(price);
        int ruble = price.indexOf('₽'); if (ruble >= 0) fare.setSpan(new ForegroundColorSpan(Color.WHITE), ruble, ruble + 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
        if (smart) amount.setId(R.id.smart_passenger_price);
        amount.setText(fare); amount.setContentDescription((accepted ? "Принятая цена " : "Цена пассажира ") + price);
        priceRow.addView(amount, new LinearLayout.LayoutParams(0, -2, 1));
        LinearLayout badges = orderBadges(order);
        if (badges.getChildCount() > 0) {
            LinearLayout.LayoutParams badgeParams = new LinearLayout.LayoutParams(-2, -2); badgeParams.leftMargin = dp(6); priceRow.addView(badges, badgeParams);
        }
        String comment = order.isNull("description") ? "" : order.optString("description");
        if (comment.trim().isEmpty()) comment = order.isNull("comment") ? "" : order.optString("comment");
        if (!comment.trim().isEmpty()) {
            TextView note = text(comment, 16, TEXT, false); note.setId(smart ? R.id.smart_description : R.id.order_details_description);
            note.setPadding(0, dp(12), 0, 0); note.setLineSpacing(dp(2), 1);
            summary.addView(note, new LinearLayout.LayoutParams(-1, -2));
        }
        appendProfitabilitySummary(summary, order);
    }

    private void appendProfitabilitySummary(LinearLayout summary, JSONObject order) {
        JSONObject prediction = order.optJSONObject("profitability");
        if (prediction == null) return;
        ProfitabilityPresentation presentation = ProfitabilityPresentation.from(
                !prediction.has("profitability_known") || prediction.optBoolean("profitability_known"),
                prediction.optDouble("probability", Double.NaN),
                prediction.optDouble("estimated_gross_per_hour", Double.NaN));
        TextView estimate = text(presentation.text, 12, MUTED, false);
        estimate.setPadding(0, dp(8), 0, 0); estimate.setLineSpacing(dp(2), 1);
        estimate.setContentDescription(presentation.accessibility);
        summary.addView(estimate, new LinearLayout.LayoutParams(-1, -2));
    }

    private void detailRoute(LinearLayout parent, String letter, String address, int color, boolean bold) {
        LinearLayout row = row(); row.setPadding(0, dp(7), 0, dp(7));
        TextView marker = text(letter, 14, CARD, true); marker.setGravity(Gravity.CENTER); marker.setBackground(background(color, 12, 0));
        row.addView(marker, new LinearLayout.LayoutParams(dp(24), dp(24)));
        TextView label = text(address, 17, TEXT, bold); label.setPadding(dp(9), 0, 0, 0); label.setLineSpacing(dp(2), 1);
        row.addView(label, new LinearLayout.LayoutParams(0, -2, 1)); parent.addView(row);
    }

    private TextView detailBidButton(String label, int color, int id, String description, View.OnClickListener listener) {
        TextView view = detailActionButton(label, color, CARD, listener); view.setId(id); view.setContentDescription(description);
        view.setPadding(dp(5), dp(6), dp(5), dp(6)); view.setMaxLines(1);
        view.setAutoSizeTextTypeUniformWithConfiguration(10, 18, 1, TypedValue.COMPLEX_UNIT_SP);
        return view;
    }

    private TextView detailActionButton(String label, int color, int foreground, View.OnClickListener listener) {
        TextView view = button(label, color, foreground, listener);
        view.setTypeface(Typeface.DEFAULT, Typeface.NORMAL); view.setTextSize(18);
        view.setPadding(dp(12), dp(6), dp(12), dp(6)); view.setBackground(background(color, 14, 0));
        return view;
    }

    private void addDetailAction(View view) {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, dp(48));
        lp.topMargin = detailActions.getChildCount() == 0 ? 0 : dp(8); detailActions.addView(view, lp);
    }

    private void addDetailBid(LinearLayout row, View view, int index) {
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(0, dp(48), 1);
        lp.leftMargin = index == 0 ? 0 : dp(4); lp.rightMargin = index == 3 ? 0 : dp(4); row.addView(view, lp);
    }

    private static double quickOfferPrice(JSONObject order, int extra) {
        if (order == null || order.isNull("offered_price")) return Double.NaN;
        try {
            BigDecimal base = new BigDecimal(order.get("offered_price").toString());
            if (base.signum() <= 0) return Double.NaN;
            double amount = base.add(BigDecimal.valueOf(extra)).setScale(2, RoundingMode.HALF_UP).doubleValue();
            return validOfferPrice(amount) ? amount : Double.NaN;
        } catch (Exception ignored) { return Double.NaN; }
    }

    private void acceptQuickBid(int extra) {
        JSONObject order = currentDetailOrder();
        if (order != null) acceptOrder(order, quickOfferPrice(order, extra), false);
    }

    private void showIncome() {
        if (isRecorded()) {
            placeholder("Демонстрационные поездки", "Здесь показаны только принятые и завершённые вами поездки. Исторический доход водителя в записи отсутствует.");
        }
        LinearLayout daily = row(); daily.setPadding(dp(6), dp(12), dp(6), dp(16));
        daily.addView(text(dayLabel(income.optString("date")), 21, TEXT, true), new LinearLayout.LayoutParams(0, -2, 1));
        daily.addView(text(money(income.optDouble("gross_revenue")), 23, TEXT, true)); content.addView(daily);
        LinearLayout summary = card(content);
        summary.addView(text(income.optInt("completed_rides") + " завершённых поездок", 15, TEXT, true));
        summary.addView(button("Итог дня с помощником", SURFACE, CYAN, v -> ask("daily_report", "Подведи итог дня", null)));
        JSONArray trips = income.optJSONArray("trips");
        if (trips == null || trips.length() == 0) { placeholder("Начало новой смены", "Завершённые демонстрационные поездки появятся здесь."); return; }
        for (int i = 0; i < trips.length(); i++) {
            JSONObject trip = trips.optJSONObject(i); if (trip == null) continue;
            LinearLayout panel = card(content); LinearLayout top = row();
            top.addView(text(time(trip.optString("done_ts")), 14, MUTED, false), new LinearLayout.LayoutParams(0, -2, 1));
            top.addView(text("Выполнено", 14, LIME, false)); panel.addView(top); space(panel, 9);
            route(panel, "А", trip.optString("from_label", "Место подачи"), CYAN);
            route(panel, "Б", trip.optString("to_label", "Место назначения"), LIME);
            LinearLayout price = row(); price.addView(text(money(trip.optDouble("fare")) + "  ", 22, TEXT, false));
            if (trip.has("service") && !trip.isNull("service") && !trip.optString("service").isEmpty())
                price.addView(chip(trip.optString("service"), CYAN, CARD));
            panel.addView(price);
        }
    }

    private void showState() {
        if (isRecorded()) { toast("Состояние водителя воспроизводится из записи"); return; }
        if (!requireConnection()) return;
        if ("on_trip".equals(session.optString("status"))) { toast("Сначала завершите текущую поездку в ленте"); return; }
        new AlertDialog.Builder(this).setTitle("Состояние водителя")
                .setItems(new String[]{"На линии", "Перерыв", "Не на линии"}, (dialog, which) -> {
                    String[] states = {"available", "break", "offline"}; mutate("/demo/state", obj("status", states[which]), value -> refresh());
                }).setNegativeButton("Отмена", null).show();
    }

    private boolean notificationsEnabled() { return session.optBoolean("notifications_enabled", true); }

    private void toggleNotifications() {
        if (!requireConnection() || notificationsUpdating || tripSkipping) return;
        boolean enabled = !notificationsEnabled();
        stateRevision++;
        notificationsUpdating = true;
        render();
        ApiClient client = api;
        work(() -> client.post("/demo/notifications", obj("enabled", enabled)), result -> {
            notificationsUpdating = false;
            put(session, "notifications_enabled", result.optBoolean("notifications_enabled", enabled));
            if (!enabled) closeSmartOffer();
            render(); refresh();
            toast(enabled ? "Уведомления включены" : "Уведомления выключены");
        }, error -> { notificationsUpdating = false; render(); showError(readable(error)); });
    }

    /** The two-position control affects notifications, never the current trip state. */
    private final class NotificationSwitch extends FrameLayout {
        private final boolean checked;
        private final TextView thumb;
        NotificationSwitch(boolean enabled) {
            super(MainActivity.this); checked = enabled;
            setBackground(background(BG, 25, enabled ? FREE_SWITCH : BUSY_SWITCH));
            setFocusable(true); setClickable(true);
            setContentDescription(enabled ? "Свободен. Уведомления включены" : "Занят. Уведомления выключены");
            thumb = text(enabled ? "Свободен" : "Занят", 16, CARD, false);
            thumb.setGravity(Gravity.CENTER); thumb.setBackground(background(enabled ? FREE_SWITCH : BUSY_SWITCH, 23, 0));
            thumb.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO);
            FrameLayout.LayoutParams position = new FrameLayout.LayoutParams(0, -1, enabled ? Gravity.RIGHT : Gravity.LEFT);
            position.setMargins(dp(3), dp(3), dp(3), dp(3)); addView(thumb, position);
        }
        @Override protected void onMeasure(int widthSpec, int heightSpec) {
            FrameLayout.LayoutParams position = (FrameLayout.LayoutParams) thumb.getLayoutParams();
            int width = Math.max(dp(80), MeasureSpec.getSize(widthSpec) / 2 - dp(3));
            if (position.width != width) { position.width = width; thumb.setLayoutParams(position); }
            super.onMeasure(widthSpec, heightSpec);
        }
        @Override public void onInitializeAccessibilityNodeInfo(AccessibilityNodeInfo info) {
            super.onInitializeAccessibilityNodeInfo(info); info.setClassName("android.widget.Switch");
            info.setCheckable(true); info.setChecked(checked);
        }
    }

    private void showDistrict() {
        LinearLayout location = card(content);
        location.addView(text("Ваш текущий район", 16, MUTED, false));
        TextView current = text("Район " + session.optString("zone", "—"), 30, CYAN, true);
        current.setId(R.id.district_current_zone); current.setPadding(0, dp(12), 0, dp(12));
        location.addView(current);
        boolean onTrip = "on_trip".equals(session.optString("status"));
        TextView choose = button(zoneUpdating ? "Меняем район…" : "Выбрать район", SURFACE, TEXT, v -> chooseDistrict());
        choose.setId(R.id.district_select); choose.setEnabled(!isRecorded() && !onTrip && !zoneUpdating && !tripSkipping);
        choose.setAlpha(choose.isEnabled() ? 1f : .45f);
        if (!isRecorded()) location.addView(choose);
        paragraph(location, isRecorded() ? "Район водителя задаётся записью и не меняется вручную." : onTrip ? "Район можно изменить после завершения текущей поездки."
                : "Выберите район, где вы ожидаете заказы. Состояние смены останется прежним.", MUTED);
        LinearLayout clock = card(content);
        clock.addView(text("Текущее время города", 16, MUTED, false));
        TextView now = text(compactDate(session.optString("simulated_at")), 23, TEXT, true);
        now.setId(R.id.district_current_time); now.setPadding(0, dp(12), 0, dp(4)); clock.addView(now);
        paragraph(clock, "Время Якутска. Дату и скорость воспроизведения задают в панели сервера.", MUTED);
    }

    private void chooseDistrict() {
        if (isRecorded()) return;
        if (!requireConnection() || zoneUpdating || tripSkipping) return;
        if ("on_trip".equals(session.optString("status"))) { toast("Завершите поездку перед сменой района"); return; }
        String[] districts = new String[57];
        for (int i = 0; i < districts.length; i++) districts[i] = "Район " + (i + 1);
        int selected = session.optInt("zone", 1) - 1;
        new AlertDialog.Builder(this).setTitle("Район ожидания заказов")
                .setSingleChoiceItems(districts, selected >= 0 && selected < districts.length ? selected : -1,
                        (dialog, which) -> { dialog.dismiss(); changeDistrict(String.valueOf(which + 1)); })
                .setNegativeButton("Отмена", null).show();
    }

    private void changeDistrict(String zone) {
        if (isRecorded()) return;
        if (!requireConnection() || zoneUpdating || tripSkipping) return;
        if ("on_trip".equals(session.optString("status"))) { toast("Завершите поездку перед сменой района"); return; }
        if (zone.equals(session.optString("zone"))) return;
        zoneUpdating = true;
        final int revision = ++stateRevision;
        JSONObject change = obj("status", session.optString("status", "available"), "zone", zone);
        ApiClient client = api; render();
        work(() -> client.post("/demo/state", change), result -> {
            zoneUpdating = false;
            if (revision == stateRevision) session = result;
            render(); refresh(); toast("Район изменён");
        }, error -> { zoneUpdating = false; render(); refresh(); showError(readable(error)); });
    }

    private void acceptOrder(JSONObject order, Double price) {
        acceptOrder(order, price, true);
    }

    private void acceptOrder(JSONObject order, Double price, boolean aiQuote) {
        if (price != null && !validOfferPrice(price)) { toast(aiQuote ? "Для этого заказа нет доступной ставки AI" : "Эта ставка недоступна"); return; }
        submitOrder(order, price);
    }
    private void proposePrice(JSONObject order) {
        if (!requireOrderAvailable(order)) return;
        stopSpeechPlayback(); holdVoice("Введите свою ставку • распознавание на паузе");
        selectedOrder = order.optString("order_id");
        LinearLayout panel = column(); panel.setPadding(dp(22), dp(8), dp(22), dp(16));
        paragraph(panel, orderRoute(order) + "\nЦена пассажира: " + money(order.optDouble("offered_price")), TEXT);
        EditText amount = input("Ваша ставка, ₽", ""); amount.setId(R.id.custom_price_input);
        amount.setInputType(InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_DECIMAL); panel.addView(amount);
        paragraph(panel, "В демонстрации принятие вашего предложения моделируется.", MUTED);
        AlertDialog dialog = new AlertDialog.Builder(this).setTitle("Предложить свою цену")
                .setView(panel).setNegativeButton("Отмена", null).setPositiveButton("Предложить", null).create();
        showOrderDialog(dialog);
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setId(R.id.custom_price_submit);
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
            double value;
            try { value = Double.parseDouble(amount.getText().toString().trim().replace(',', '.')); }
            catch (NumberFormatException error) { amount.setError("Введите цену числом"); return; }
            if (!Double.isFinite(value) || value <= 0 || value > 100000) {
                amount.setError("Цена должна быть больше 0 и не больше 100 000 ₽"); return;
            }
            if (Math.abs(value * 100 - Math.rint(value * 100)) > .00001) {
                amount.setError("Укажите не больше двух знаков после запятой"); return;
            }
            if (orderDialogClient != api || !orderDialogRunId.equals(session.optString("run_id"))) {
                dialog.dismiss(); toast("Подключение или период симуляции изменились. Откройте заказ заново."); refresh(); return;
            }
            amount.setError(null); submitOrder(order, value);
        });
        amount.requestFocus();
        if (dialog.getWindow() != null) dialog.getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE | WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_VISIBLE);
    }
    private void showOrderDialog(AlertDialog dialog) {
        if (orderDialog != null) orderDialog.dismiss();
        orderDialog = dialog; orderDialogRunId = session.optString("run_id"); orderDialogClient = api;
        dialog.setOnDismissListener(closed -> { if (orderDialog == dialog) { orderDialog = null; resumeVoice(); } });
        dialog.show();
        if (dialog.getWindow() != null) dialog.getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);
    }
    private void submitOrder(JSONObject order, Double price) {
        if (isRecorded()) {
            if (order != null && (price == null || validOfferPrice(price)))
                submitRecordedCommand(price == null ? "Бери" : "Ставь " + BigDecimal.valueOf(price).stripTrailingZeros().toPlainString() + " рублей", "button", "", order);
            return;
        }
        if (orderSubmitting || tripSkipping || smartSubmitting || notificationsUpdating || zoneUpdating
                || tripScreenState.isPending() || tripScreenState.isLocked()) return;
        if (!requireOrderAvailable(order)) { refresh(); return; }
        if (price != null && !validOfferPrice(price)) { toast("Эта ставка недоступна"); return; }
        final JSONObject latest = findOrder(order.optString("order_id"));
        final String orderId = latest.optString("order_id");
        final String runId = session.optString("run_id");
        final TripTrace trace = tripTrace("accept", orderId);
        pendingTripTrace = trace;
        stateRevision++;
        orderSubmitting = true; tripScreenState.beginMutation(); pendingTripOrder = latest;
        selectedOrder = orderId;
        stopSpeechPlayback();
        if (orderDialog != null) orderDialog.dismiss();
        closeOrderDetails(); closeSheet();
        holdVoice("Принимаем заказ…");
        render();
        markTripFrame(trace, "trip_screen_pending");
        ApiClient client = api;
        JSONObject acceptance = obj("run_id", runId);
        if (price != null) put(acceptance, "price", price);
        actionWork(trace, () -> client.traced(trace).post("/demo/orders/" + orderId + "/accept", acceptance), result -> {
            if (client != api || !runId.equals(session.optString("run_id"))) return;
            orderSubmitting = false; stateRevision++; tripScreenState.beginMutation();
            if (applyTripSnapshot(result.optJSONObject("trip_snapshot"), runId)) {
                resumeVoice();
                toast(price == null ? "Заказ принят в демонстрации" : "Ваша ставка принята в демонстрации");
                finishVoiceAction();
                return;
            }
            try { pendingTripOrder = new JSONObject(latest.toString()); } catch (Exception ignored) { pendingTripOrder = latest; }
            put(pendingTripOrder, "status", "accepted");
            put(pendingTripOrder, "offered_price", result.optDouble("accepted_price", price == null ? latest.optDouble("offered_price") : price));
            put(session, "status", "on_trip"); put(session, "active_order_id", orderId);
            saveTripCache();
            render(); resumeVoice();
            toast(price == null ? "Заказ принят в демонстрации" : "Ваша ставка принята в демонстрации"); refresh(); finishVoiceAction();
        }, error -> {
            orderSubmitting = false; stateRevision++;
            voiceActionFeedback = "";
            // A lost response can still mean the server accepted the order.
            updateActiveTrip(); refresh(); resumeVoice(); showError(readable(error));
        });
    }
    private String orderRoute(JSONObject order) {
        return order.optString("from_label", "Район " + order.optString("from_zone")) + "\n→ "
                + order.optString("to_label", "Район " + order.optString("to_zone"));
    }
    private String orderUnavailableReason(JSONObject order, boolean accepting) {
        if (order == null || order.optString("order_id").isEmpty()) return "Заказ недоступен. Обновите ленту.";
        if (isRecorded()) return ""; // Server revalidates the recorded as-of snapshot when submitted.
        String status = order.optString("status", "open");
        if (!status.equals("open")) return status.equals("accepted") ? "Заказ уже принят" : "Заказ больше недоступен";
        String expires = order.optString("expires_ts", "").replace('T', ' ');
        String now = session.optString("simulated_at", "").replace('T', ' ');
        if (expires.length() >= 19 && now.length() >= 19 && expires.substring(0, 19).compareTo(now.substring(0, 19)) <= 0) return "Время предложения истекло. Обновите ленту.";
        if (session.optString("status").equals("on_trip")) return "Сначала завершите текущую поездку";
        if (accepting && !session.optString("status").equals("available")) return "Для принятия заказа нужен статус «Свободен»";
        return "";
    }
    private boolean requireOrderAvailable(JSONObject order) {
        if (!requireConnection()) return false;
        JSONObject latest = order == null ? null : findOrder(order.optString("order_id"));
        String reason = orderUnavailableReason(latest, true);
        if (!reason.isEmpty()) { toast(reason); return false; }
        return true;
    }
    private boolean requireQuoteAvailable(JSONObject order) {
        if (!requireConnection()) return false;
        JSONObject latest = order == null ? null : findOrder(order.optString("order_id"));
        String reason = orderUnavailableReason(latest != null ? latest : order, false);
        if (!reason.isEmpty()) { toast(reason); return false; }
        return true;
    }
    private void orderActions(LinearLayout parent, JSONObject order) {
        LinearLayout actions = row();
        TextView accept = button("Принять за\n" + money(order.optDouble("offered_price")), CYAN, CARD, v -> acceptOrder(order, null));
        TextView custom = button("Своя цена", SURFACE, TEXT, v -> proposePrice(order));
        accept.setMinHeight(dp(64)); custom.setMinHeight(dp(64));
        accept.setId(R.id.order_actions_accept); custom.setId(R.id.order_actions_custom);
        accept.setContentDescription("Принять заказ " + order.optString("order_id") + " за " + money(order.optDouble("offered_price")));
        custom.setContentDescription("Предложить свою цену для заказа " + order.optString("order_id"));
        addEqual(actions, accept); addEqual(actions, custom); parent.addView(actions);
        String reason = orderUnavailableReason(order, true);
        if (!reason.isEmpty()) {
            accept.setEnabled(false); custom.setEnabled(false);
            accept.setAlpha(.45f); custom.setAlpha(.45f);
            paragraph(parent, reason, MUTED);
        }
    }
    private void priceComparison(LinearLayout parent, JSONObject order) {
        LinearLayout priceRow = row(); priceRow.setBaselineAligned(false);
        TextView quote = text("AI ставка: " + optionalMoney(order, "ai_recommended_price"), 16, CYAN, true);
        quote.setId(R.id.order_ai_price); quote.setPadding(0, dp(8), 0, dp(4));
        quote.setClickable(false); quote.setFocusable(false);
        priceRow.addView(quote, new LinearLayout.LayoutParams(0, -2, 1));
        double aiPrice = order.optDouble("ai_recommended_price", Double.NaN);
        TextView propose = button("Предложить", SURFACE, CYAN, v -> acceptOrder(order, aiPrice));
        propose.setId(R.id.order_actions_ai_propose);
        propose.setTextSize(14);
        LinearLayout.LayoutParams proposeParams = new LinearLayout.LayoutParams(-2, -2);
        proposeParams.leftMargin = dp(8); priceRow.addView(propose, proposeParams);
        boolean available = validOfferPrice(aiPrice) && orderUnavailableReason(order, true).isEmpty();
        propose.setContentDescription(available ? "Предложить ставку AI " + money(aiPrice) + " для заказа " + order.optString("order_id")
                : "Предложение ставки AI недоступно для заказа " + order.optString("order_id"));
        propose.setEnabled(available); propose.setAlpha(available ? 1f : .45f);
        parent.addView(priceRow, new LinearLayout.LayoutParams(-1, -2));
        if (order.has("ai_recommended_price")) {
            double delta = order.optDouble("ai_price_delta", Double.NaN);
            if (Double.isFinite(delta) && Math.abs(delta) >= .01)
                parent.addView(text((delta > 0 ? "+" : "−") + money(Math.abs(delta)) + " к цене пассажира", 12, delta > 0 ? CYAN : MUTED, false));
        }
        if ("csv_replay".equals(order.optString("source_kind"))) {
            TextView source = text("Из архива · заказ " + order.optString("source_order_id"), 11, MUTED, false);
            source.setPadding(0, dp(8), 0, dp(8)); parent.addView(source);
        }
    }
    private static boolean validOfferPrice(double price) {
        return Double.isFinite(price) && price > 0 && price <= 100000
                && Math.abs(price * 100 - Math.rint(price * 100)) <= .00001;
    }
    private void complete(JSONObject order) {
        if (isRecorded()) {
            if (order != null && !recordedCommandPending) submitRecordedCommand("Заверши поездку", "button", "", order);
            return;
        }
        if (tripSkipping || orderSubmitting || smartSubmitting || notificationsUpdating || zoneUpdating
                || tripScreenState.isPending() || order == null || !"accepted".equals(order.optString("status"))) return;
        if (!requireConnection()) return;
        final String orderId = order.optString("order_id");
        JSONObject latest = findOrder(orderId);
        if (latest == null || !"accepted".equals(latest.optString("status"))) { refresh(); return; }
        stateRevision++; tripSkipping = true; tripScreenState.beginMutation();
        final String runId = session.optString("run_id");
        final TripTrace trace = tripTrace("complete", orderId); pendingTripTrace = trace;
        stopSpeechPlayback(); holdVoice("Завершаем поездку…"); updateActiveTrip();
        ApiClient client = api;
        actionWork(trace, () -> client.traced(trace).post("/demo/orders/" + orderId + "/complete", obj("run_id", runId)), result -> {
            if (client != api || !runId.equals(session.optString("run_id"))) return;
            tripSkipping = false; stateRevision++; closeOrderDetails();
            if (!applyTripSnapshot(result.optJSONObject("trip_snapshot"), runId)) { updateActiveTrip(); refresh(); }
            else if (!tripScreenState.isLocked()) refresh();
            resumeVoice(); toast("Поездка завершена"); finishVoiceAction();
        }, error -> { voiceActionFeedback = ""; tripSkipping = false; stateRevision++; updateActiveTrip(); refresh(); resumeVoice(); showError(readable(error)); });
    }
    private void skipToSmartOffer(JSONObject order) {
        if (isRecorded()) return;
        if (!requireConnection() || order == null || !"accepted".equals(order.optString("status")) || tripSkipping || notificationsUpdating || zoneUpdating || orderSubmitting || tripScreenState.isPending()) return;
        stateRevision++;
        tripSkipping = true;
        tripScreenState.beginMutation();
        final String runId = session.optString("run_id");
        final TripTrace trace = tripTrace("skip", order.optString("order_id")); pendingTripTrace = trace;
        stopSpeechPlayback(); holdVoice("Переходим к смарт-уведомлению…"); render(); updateOrderDetails();
        ApiClient client = api;
        actionWork(trace, () -> client.traced(trace).post("/demo/orders/" + order.optString("order_id") + "/skip", obj("run_id", runId)), result -> {
            if (client != api || !runId.equals(session.optString("run_id"))) return;
            tripSkipping = false;
            stateRevision++;
            put(session, "simulated_at", result.optString("simulated_at"));
            JSONObject offer = result.optJSONObject("smart_offer");
            closeOrderDetails();
            if (!applyTripSnapshot(result.optJSONObject("trip_snapshot"), runId)) { render(); refresh(); }
            else if (!tripScreenState.isLocked()) refresh();
            if ("smart_offer".equals(result.optString("outcome")) && offer != null) {
                showSmartOffer(offer);
            } else {
                resumeVoice();
                toast("Подходящего смарт-уведомления нет. Поездка завершена");
            }
        }, error -> {
            tripSkipping = false; render(); refresh(); updateOrderDetails(); resumeVoice(); showError(readable(error));
        });
    }
    private void mutate(String path, JSONObject body, Done<JSONObject> done) {
        if (!requireConnection()) return;
        stateRevision++;
        ApiClient client = api;
        work(() -> client.post(path, body), done, error -> showError(readable(error)));
    }

    private void showConnection(boolean cancellable) {
        if (connectionDialog != null && connectionDialog.isShowing()) return;
        LinearLayout panel = column(); panel.setPadding(dp(22), dp(18), dp(22), dp(12));
        paragraph(panel, "Компьютер и телефон должны быть в одной сети Wi-Fi. Адрес и код появятся при запуске демосервера.", MUTED);
        EditText server = input("Адрес сервера", preferences.getString("server", "http://10.0.2.2:8002")); server.setId(R.id.server_input); server.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI); panel.addView(server);
        EditText code = input("Код подключения", ""); code.setId(R.id.pairing_input); code.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD); panel.addView(code);
        String rememberedDriver = ConnectionIdentity.inputDefault(preferences.getString("manual_driver", ""),
                preferences.getBoolean("recorded_mode", false), preferences.getString("driver", ""));
        EditText driver = input("Номер водителя (для CSV необязательно)", rememberedDriver); driver.setId(R.id.driver_input); driver.setInputType(InputType.TYPE_CLASS_NUMBER); panel.addView(driver);
        TextView message = text("Запись CSV: порт 8002, номер водителя и район определятся автоматически. Для городского режима укажите номер. На телефоне используйте IP компьютера; 10.0.2.2 — только для эмулятора.", 12, MUTED, false); message.setPadding(0, dp(10), 0, dp(10)); panel.addView(message);
        ScrollView connectionScroll = new ScrollView(this); connectionScroll.addView(panel);
        AlertDialog dialog = new AlertDialog.Builder(this).setTitle("Подключить к серверу").setView(connectionScroll)
                .setPositiveButton("Подключить", null).setNegativeButton("Позже", (d, w) -> { }).create();
        connectionDialog = dialog; dialog.setCancelable(cancellable); dialog.show();
        if (dialog.getWindow() != null) dialog.getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setId(R.id.connect_button);
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
            String base;
            try { base = ApiClient.normalizedUrl(server.getText().toString()); } catch (Exception error) { message.setText(error.getMessage()); message.setTextColor(ROSE); return; }
            String pairing = code.getText().toString().trim(), driverId = driver.getText().toString().trim();
            if (pairing.isEmpty()) { message.setText("Введите код подключения"); message.setTextColor(ROSE); return; }
            dialog.getButton(AlertDialog.BUTTON_POSITIVE).setEnabled(false); message.setText("Подключение…"); message.setTextColor(CYAN);
            ApiClient client = new ApiClient(base, ""); connectionClient = client;
            work(() -> client.post("/demo/connect", obj("driver_id", driverId, "pairing_code", pairing)), result -> {
                String token = result.optString("access_token");
                if (token.isEmpty()) { message.setText("Сервер не выдал токен"); dialog.getButton(AlertDialog.BUTTON_POSITIVE).setEnabled(true); return; }
                JSONObject pairedSession = result.optJSONObject("session");
                boolean pairedRecorded = "recorded_shift".equals(result.optString("mode"))
                        || pairedSession != null && "recorded_shift".equals(pairedSession.optString("mode"));
                String resolvedDriver = ConnectionIdentity.canonical(result.optString("driver_id"),
                        pairedSession == null ? "" : pairedSession.optString("driver_id"), driverId, preferences.getString("driver", ""));
                if (resolvedDriver.isEmpty()) {
                    message.setText("Сервер не сообщил номер водителя. Проверьте выбранную запись CSV.");
                    message.setTextColor(ROSE); dialog.getButton(AlertDialog.BUTTON_POSITIVE).setEnabled(true); return;
                }
                generation++; lastNotification = 0; refreshing = false; tripRefreshing = false; polling = false;
                voiceUiContext = null; voiceUiPending = false; voiceActionFeedback = "";
                tripSkipping = false; notificationsUpdating = false; zoneUpdating = false; smartPolling = false; orderSubmitting = false;
                clearSessionViews();
                mapLayout = null; mapClient = null; mapError = ""; mapLoading = false;
                voice.stop(); stopSpeechPlayback(); voiceBusy = false;
                preferences.edit().putString("server", base).putString("driver", resolvedDriver).putString("token", token)
                        .putString("manual_driver", ConnectionIdentity.rememberInput(driverId, rememberedDriver))
                        .putBoolean("recorded_mode", pairedRecorded)
                        .remove("trip_cache_order").remove("trip_cache_session").remove("trip_cache_next").apply();
                api = new ApiClient(base, token);
                if (!pairedRecorded) tripScreenState.beginMutation();
                dialog.dismiss(); render(); refresh();
            }, error -> {
                boolean missingCityDriver = driverId.isEmpty() && error instanceof ApiClient.ApiException && ((ApiClient.ApiException)error).status == 422;
                message.setText(missingCityDriver ? "Для городского режима укажите номер водителя. Для записи CSV используйте адрес сервера на порту 8002." : readable(error));
                message.setTextColor(ROSE); dialog.getButton(AlertDialog.BUTTON_POSITIVE).setEnabled(true);
            });
        });
    }

    private void showSettings() {
        LinearLayout panel = column(); panel.setPadding(dp(20), dp(6), dp(20), dp(10));
        paragraph(panel, "Настройки водителя и подключения к серверу.", MUTED);
        ScrollView settingsScroll = new ScrollView(this); settingsScroll.addView(panel);
        AlertDialog dialog = new AlertDialog.Builder(this).setTitle("Настройки демонстрации").setView(settingsScroll).setNegativeButton("Закрыть", null).create();
        panel.addView(button(isRecorded() ? "Район из записи" : "Выбрать район", SURFACE, CYAN, v -> { dialog.dismiss(); tab = 4; render(); }));
        panel.addView(button("Состояние смены", SURFACE, TEXT, v -> { dialog.dismiss(); showState(); }));
        panel.addView(button("Подключение к компьютеру", CARD, TEXT, v -> { dialog.dismiss(); showConnection(true); }));
        dialog.show();
        if (dialog.getWindow() != null) dialog.getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);
    }

    private void showDrawer() {
        if (drawer != null) return;
        drawer = new FrameLayout(this); drawer.setId(R.id.drawer); drawer.setBackgroundColor(0xAA000000);
        root.addView(drawer, new FrameLayout.LayoutParams(-1, -1));
        FrameLayout overlay = drawer; overlay.setOnClickListener(v -> { root.removeView(overlay); drawer = null; });
        ScrollView scroll = new ScrollView(this); scroll.setBackgroundColor(BG); scroll.setOnClickListener(v -> { });
        FrameLayout.LayoutParams lp = new FrameLayout.LayoutParams((int)(getResources().getDisplayMetrics().widthPixels * .84), -1, Gravity.START);
        overlay.addView(scroll, lp);
        LinearLayout menu = column(); menu.setPadding(dp(16), dp(18), dp(16), dp(20)); scroll.addView(menu);
        LinearLayout identity = row(); identity.setPadding(0, 0, 0, dp(12));
        TextView avatar = text(initials(session.optString("display_name", "Водитель")), 24, TEXT, true); avatar.setGravity(Gravity.CENTER); avatar.setBackground(background(SURFACE, 35, 0)); identity.addView(avatar, new LinearLayout.LayoutParams(dp(56), dp(56)));
        LinearLayout details = column(); details.setPadding(dp(14), 0, 0, 0);
        details.addView(text(session.optString("display_name", "Водитель " + preferences.getString("driver", "23357")), 23, TEXT, false));
        details.addView(text("★★★★★ " + number(session.optDouble("rating", 5), 1) + " (" + session.optInt("rating_count", 84) + ")", 15, Color.rgb(246,220,74), false));
        identity.addView(details, new LinearLayout.LayoutParams(0, -2, 1)); menu.addView(identity);
        menu.addView(chip(session.optString("role", "Водитель / курьер"), CYAN, CARD)); space(menu, 18);
        String[] titles = {"Заказы", "Мой кабинет", "Межгород", "Разрешение на такси", "Безопасность", "Настройки", "Помощь", "Служба поддержки", "Онлайн-регистрация"};
        String[] icons = {"car", "person", "globe", "document", "shield", "settings", "info", "chat", "edit"};
        for (int i = 0; i < titles.length; i++) {
            LinearLayout item = row(); item.setMinimumHeight(dp(55)); item.setPadding(dp(2), 0, dp(2), 0);
            item.addView(new Icon(icons[i], MUTED), new LinearLayout.LayoutParams(dp(25), dp(25)));
            TextView label = text(titles[i], 19, MUTED, false); label.setPadding(dp(18), 0, 0, 0); item.addView(label);
            item.setContentDescription(titles[i] + ", демонстрационная кнопка"); item.setOnClickListener(v -> toast("Демонстрационная кнопка")); menu.addView(item);
        }
        space(menu, 14); menu.addView(button("Стать пассажиром", LIME, CARD, v -> toast("Демонстрационная кнопка. Приложение остаётся для водителя.")));
        paragraph(menu, "Демо-профиль водителя\nКнопки этого меню — образец интерфейса.", MUTED);
        LinearLayout social = row(); social.setGravity(Gravity.CENTER); social.addView(button("VK", SURFACE, CYAN, v -> toast("Демонстрационная кнопка"))); social.addView(button("Telegram", SURFACE, CYAN, v -> toast("Демонстрационная кнопка"))); menu.addView(social);
    }

    private final Runnable voiceRetry = () -> ensureVoiceStarted(false);
    private final Runnable voiceAckReset = () -> { voiceAcknowledgedUntil = 0; updateVoiceViews(); };

    private void updateVoiceViews() {
        boolean blocked = visible && connected && voiceEnabled && voice.isMicrophoneBlocked();
        String message = !connected ? "Голосовой помощник: подключитесь к серверу"
                : !voiceEnabled ? "Микрофон выключен • нажмите «Эй, драйви»" : blocked ? MICROPHONE_BLOCKED : voiceState;
        boolean active = visible && connected && voiceEnabled && listeningForQuestion && !voiceBusy && !blocked;
        boolean acknowledged = visible && connected && voiceEnabled && !active && !blocked && SystemClock.uptimeMillis() < voiceAcknowledgedUntil;
        if (mainVoiceIndicator != null) mainVoiceIndicator.update(active, acknowledged, message);
        if (sheetVoiceIndicator != null) sheetVoiceIndicator.update(active, acknowledged, message);
        if (voicePanelStatus != null) voicePanelStatus.setText(message);
        if (voiceTranscript != null) voiceTranscript.setText(heardText.isEmpty() ? "Здесь появится распознанный вопрос" : "Вы сказали: «" + heardText + "»");
        if (voiceToggle != null) {
            voiceToggle.setText(voiceEnabled ? "Выключить микрофон" : "Включить голосовое управление");
            voiceToggle.setContentDescription(voiceToggle.getText());
        }
    }

    private void ensureVoiceStarted(boolean allowInitialPermission) {
        if (recordedSessionFinished()) { voice.stop(); return; }
        if (smartDialog != null && !canShowSmartOffer(smartOffer)) { closeSmartOffer(); return; }
        if (smartDialog != null && !isRecorded()) return;
        if (!visible || !connected || api == null || !voiceEnabled || voiceBusy || audioPending || player != null || orderDialog != null) return;
        if (isRecorded() && (recordedCommandPending || recordedSpeech.busy() || smartPriceDialog != null)) return;
        if (isRecorded()) {
            JSONObject state = session.optJSONObject("recorded_state");
            if (state == null || !"running".equals(state.optString("status"))) {
                voice.stop(); voiceState = "Запись запускается в панели сервера"; updateVoiceViews(); return;
            }
        }
        if (voiceFailureClient != api) { voiceFailureClient = api; voiceFailures = 0; voiceRetryNotBefore = 0; }
        if (SystemClock.uptimeMillis() < voiceRetryNotBefore) return;
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            voiceState = "Для «Эй, драйви» нужен доступ к микрофону";
            updateVoiceViews();
            if (allowInitialPermission && !permissionPrompted && !preferences.getBoolean("microphone_requested", false)) requestMicrophone();
            return;
        }
        if (isRecorded() && smartDialog != null && smartOffer != null
                && !ConnectionIdentity.clean(smartOffer.optString("reply_context_id")).isEmpty()) {
            // Only the explicit server-authorized notification context may open
            // a silent reply channel. Old servers still wait for finished audio.
            recordedReplyDeadline = recordedPopupReplyDeadline();
            recordedReplyId = recordedReplyDeadline > api.serverNow() ? recordedPopupReplyContext() : "";
        }
        if (isRecorded() && !recordedReplyId.isEmpty() && recordedReplyDeadline > api.serverNow()) {
            if (!RecordedReplyBinding.matches(recordedReplyId, smartOffer != null,
                    recordedPopupReplyContext())) {
                recordedReplyId = ""; recordedReplyDeadline = 0;
                voice.start(api); showSmartListeningReady(); return;
            }
            voice.startReply(api, recordedReplyId, SystemClock.elapsedRealtime() + (long)(recordedReplyDeadline - api.serverNow()));
        } else {
            recordedReplyId = ""; recordedReplyDeadline = 0;
            voice.start(api);
        }
    }

    private void requestMicrophone() {
        permissionPrompted = true;
        preferences.edit().putBoolean("microphone_requested", true).apply();
        requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, MICROPHONE_PERMISSION);
    }

    @Override public void onRequestPermissionsResult(int code, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(code, permissions, results);
        if (code != MICROPHONE_PERMISSION) return;
        boolean granted = results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED;
        voiceEnabled = granted;
        preferences.edit().putBoolean("voice_enabled", granted).apply();
        if (granted) { voiceFailures = 0; voiceRetryNotBefore = 0; ensureVoiceStarted(false); }
        else { voice.stop(); voiceState = "Доступ к микрофону не разрешён. Быстрые действия доступны."; toast(voiceState); }
        updateVoiceViews();
    }

    private void enableVoice() {
        if (!requireConnection()) return;
        voiceEnabled = true; voiceFailures = 0; voiceRetryNotBefore = 0;
        preferences.edit().putBoolean("voice_enabled", true).apply();
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
            ensureVoiceStarted(false);
        } else if (preferences.getBoolean("microphone_requested", false)
                && !shouldShowRequestPermissionRationale(Manifest.permission.RECORD_AUDIO)) {
            voiceState = "Разрешите микрофон в настройках Android";
            new AlertDialog.Builder(this).setTitle("Доступ к микрофону")
                    .setMessage("Чтобы слышать «Эй, драйви», включите разрешение «Микрофон» для приложения. Пока доступны быстрые действия.")
                    .setPositiveButton("Открыть настройки", (dialog, which) -> startActivity(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:" + getPackageName()))))
                    .setNegativeButton("Позже", null).show();
        } else requestMicrophone();
        updateVoiceViews();
    }

    private void holdVoice(String message) {
        handler.removeCallbacks(voiceRetry);
        voice.pauseRecognition(); listeningForQuestion = false; voiceBusy = true; voiceState = message; updateVoiceViews();
    }

    private void resumeVoice() {
        if (isRecorded()) {
            if (recordedSpeech.busy() || recordedCommandPending || orderDialog != null) return;
            voiceBusy = false; listeningForQuestion = false; ensureVoiceStarted(false); return;
        }
        if (smartDialog != null) { startSmartListening(); return; }
        if (orderDialog != null && orderDialog.isShowing()) return;
        voiceBusy = false;
        listeningForQuestion = false;
        handler.removeCallbacks(voiceAckReset); voiceAcknowledgedUntil = 0;
        if (!visible || !voiceEnabled) return;
        if (voiceRetryNotBefore == Long.MAX_VALUE) {
            voiceState = "Микрофон приостановлен • включите его снова"; updateVoiceViews(); return;
        }
        voiceState = "Возвращаемся к «Эй, драйви»…"; updateVoiceViews();
        handler.removeCallbacks(voiceRetry);
        handler.postDelayed(voiceRetry, Math.max(0, voiceRetryNotBefore - SystemClock.uptimeMillis()));
    }

    private String voiceScreen() {
        if (isRecorded() && smartDialog != null) return "smart";
        if (orderDetailsDialog != null) return "details";
        if (currentSheet != null || drawer != null) return "assistant";
        if (tripScreenState.isLocked()) return "trip";
        return new String[]{"orders", "income", "priority", "payment", "zone"}[Math.max(0, Math.min(4, tab))];
    }
    private String voiceSelectedId() {
        JSONObject smart = isRecorded() && smartOffer != null ? smartOffer.optJSONObject("order") : null;
        return smart != null ? smart.optString("order_id") : orderDetailsDialog != null ? detailOrderId : currentSheet != null ? sheetVoiceOrderId : "";
    }
    private String voiceCurrentId() { JSONObject value = currentTripOrder(); return value == null ? "" : value.optString("order_id"); }
    private String voiceQueuedId() { JSONObject value = nextTripOrder(); return value == null ? "" : value.optString("order_id"); }

    private final class UiVoiceContext {
        final ApiClient client = api;
        final Dialog sheet = currentSheet, details = orderDetailsDialog;
        final Dialog smart = smartDialog;
        final View menu = drawer;
        final VoiceUiGuard guard = new VoiceUiGuard(session.optString("run_id"), voiceScreen(), voiceSelectedId(),
                voiceCurrentId(), voiceQueuedId(), generation, stateRevision, SystemClock.elapsedRealtime());
        final JSONObject context;
        final JSONObject frozenOrders = new JSONObject();
        UiVoiceContext() {
            JSONArray refs = new JSONArray();
            JSONArray shown = smartDialog != null ? null : currentSheet != null ? sheetVoiceOrders
                    : tab == 0 && !tripScreenState.isLocked() && orderDetailsDialog == null ? orders : null;
            if (shown != null) for (int i = 0; i < Math.min(2000, shown.length()); i++) {
                JSONObject order = shown.optJSONObject(i);
                if (order == null || !"open".equals(order.optString("status", "open"))) continue;
                String id = order.optString("order_id");
                if (id.isEmpty() || frozenOrders.has(id)) continue;
                refs.put(obj("order_id", id, "profitable", order.optBoolean("profitable")));
                remember(order);
            }
            remember(findOrder(guard.selected)); remember(currentTripOrder()); remember(nextTripOrder());
            if (currentSheet != null) remember(sheetVoiceSelectedOrder);
            context = obj("run_id", guard.run, "screen", guard.screen, "orders", refs,
                    "selected_order_id", guard.selected.isEmpty() ? JSONObject.NULL : guard.selected,
                    "current_order_id", guard.current.isEmpty() ? JSONObject.NULL : guard.current,
                    "queued_order_id", guard.queued.isEmpty() ? JSONObject.NULL : guard.queued);
            if (isRecorded()) put(context, "snapshot_id", recordedSnapshot);
            if (isRecorded() && orderDetailsDialog != null && !detailRecordedNotification.isEmpty())
                put(context, "notification_id", detailRecordedNotification);
            if (isRecorded() && smartOffer != null) put(context, "notification_id", smartOffer.optString("notification_id"));
            if (isRecorded() && currentSheet != null && sheetVoiceOrders != null && !sheetVoiceAdviceViewId.isEmpty())
                put(context, "advice_view_id", sheetVoiceAdviceViewId);
        }
        void remember(JSONObject order) {
            if (order == null) return;
            try { put(frozenOrders, order.optString("order_id"), new JSONObject(order.toString())); }
            catch (Exception ignored) { /* An incomplete snapshot is never replaced with a different order. */ }
        }
        boolean matches() {
            return visible && connected && client == api && sheet == currentSheet && details == orderDetailsDialog
                    && menu == drawer && smartDialog == null && !orderSubmitting && !tripSkipping && !smartSubmitting
                    && !notificationsUpdating && !zoneUpdating && !tripScreenState.isPending()
                    && guard.matches(session.optString("run_id"), voiceScreen(), voiceSelectedId(), voiceCurrentId(),
                        voiceQueuedId(), generation, stateRevision, SystemClock.elapsedRealtime());
        }
        boolean matchesRecorded() {
            return visible && connected && client == api && sheet == currentSheet && details == orderDetailsDialog
                    && menu == drawer && smart == smartDialog && !recordedCommandPending && !smartSubmitting
                    && !notificationsUpdating && !tripScreenState.isPending()
                    && guard.matches(session.optString("run_id"), voiceScreen(), voiceSelectedId(), voiceCurrentId(),
                        voiceQueuedId(), generation, stateRevision, SystemClock.elapsedRealtime());
        }
    }
    private UiVoiceContext captureVoiceUiContext() { return new UiVoiceContext(); }

    private void executeVoiceUiCommand(String command) {
        if (isRecorded()) { submitRecordedCommand(command, "button", "", null); return; }
        if (voiceUiPending) return;
        if (!requireConnection()) { voiceUiContext = null; resumeVoice(); return; }
        final UiVoiceContext captured = voiceUiContext == null ? captureVoiceUiContext() : voiceUiContext;
        voiceUiContext = captured;
        if (!captured.matches()) { voiceUiContext = null; showVoiceInformation("Экран изменился. Повторите команду."); return; }
        voiceUiPending = true;
        holdVoice("Определяю действие…");
        final long began = SystemClock.elapsedRealtime();
        String contextId = captured.guard.current.isEmpty() ? captured.guard.selected : captured.guard.current;
        final TripTrace trace = tripTrace("voice_command", contextId);
        actionWork(trace, () -> captured.client.traced(trace).voiceCommand(obj("text", command, "context", captured.context)), result -> {
            voiceUiPending = false; voiceUiContext = null;
            android.util.Log.i("DriverVoiceUI", "plan_ms=" + (SystemClock.elapsedRealtime() - began)
                    + " status=" + result.optString("status") + " action=" + result.optString("action"));
            if (!captured.matches() || !captured.guard.run.equals(result.optString("run_id", captured.guard.run)) || !captured.guard.consume()) {
                resumeVoice(); toast("Экран или поездка изменились. Повторите команду."); return;
            }
            voiceBusy = false;
            if ("assistant".equals(result.optString("status"))) {
                boolean explicit = result.optBoolean("target_explicit");
                String targetId = captured.guard.adviceTarget(explicit, result.optString("order_id", ""));
                JSONObject order = captured.frozenOrders.optJSONObject(targetId);
                if (explicit && order == null) {
                    showVoiceInformation("Заказ изменился. Повторите запрос."); return;
                }
                ask("auto", command, order); return;
            }
            if (!"matched".equals(result.optString("status"))) {
                showVoiceInformation(result.optString("speech_text", result.optString("message", "Уточните действие и заказ."))); return;
            }
            applyVoiceUiPlan(result, captured);
        }, error -> {
            voiceUiPending = false; voiceUiContext = null;
            resumeVoice();
            showVoiceInformation(error instanceof ApiClient.ApiException && ((ApiClient.ApiException)error).status == 404
                    ? "Обновите сервер для голосового управления." : readable(error));
        });
    }

    private void applyVoiceUiPlan(JSONObject plan, UiVoiceContext captured) {
        String action = plan.optString("action"), id = plan.optString("order_id");
        JSONObject frozen = captured.frozenOrders.optJSONObject(id), latest = findOrder(id);
        if (action.equals("accept_order") || action.equals("bid_order")) {
            if (frozen == null || latest == null || !"open".equals(latest.optString("status", "open"))) {
                showVoiceInformation("Этот заказ уже недоступен. Обновите ленту."); return;
            }
            Double price = null;
            if (action.equals("bid_order")) {
                price = "ai".equals(plan.optString("price_mode")) ? frozen.optDouble("ai_recommended_price", Double.NaN) : plan.optDouble("price", Double.NaN);
                if (!validOfferPrice(price)) { showVoiceInformation("Для этого заказа нет доступной ставки. Назовите сумму."); return; }
            } else if (Math.abs(frozen.optDouble("offered_price") - latest.optDouble("offered_price")) > .001) {
                showVoiceInformation("Цена заказа изменилась. Повторите команду."); return;
            }
            voiceActionFeedback = price == null ? "Заказ принят" : "Ставка " + money(price) + " принята";
            acceptOrder(latest, price, "ai".equals(plan.optString("price_mode")));
        } else if (action.equals("complete_trip") || action.equals("skip_trip")) {
            JSONObject current = currentTripOrder();
            if (current == null || !id.equals(current.optString("order_id"))) { showVoiceInformation("Эта поездка уже изменилась."); return; }
            dismissSheet(); closeOrderDetails();
            if (action.equals("complete_trip")) { voiceActionFeedback = "Поездка завершена"; complete(current); }
            else skipToSmartOffer(current);
        } else if (action.equals("open_order")) {
            if (id.equals(voiceCurrentId())) { dismissSheet(); closeOrderDetails(); render(); resumeVoice(); }
            else if (id.equals(voiceQueuedId())) showOrderDetails(id, true);
            else if (frozen != null && latest != null) showOrderDetails(id);
            else showVoiceInformation("Этот заказ уже недоступен.");
        } else if (action.equals("navigate")) {
            if (tripScreenState.isLocked()) { showVoiceInformation("Сначала завершите текущую поездку."); return; }
            String destination = plan.optString("tab");
            int next = destination.equals("orders") ? 0 : destination.equals("income") ? 1
                    : destination.equals("priority") ? 2 : destination.equals("payment") ? 3 : destination.equals("zone") ? 4 : -1;
            if (next < 0) { showVoiceInformation("Этот раздел недоступен."); return; }
            dismissSheet(); closeOrderDetails();
            if (drawer != null) { root.removeView(drawer); drawer = null; }
            tab = next; render(); resumeVoice();
        } else if (action.equals("close")) {
            if (orderDetailsDialog != null) closeOrderDetails();
            else if (currentSheet != null) closeSheet();
            else if (drawer != null) { root.removeView(drawer); drawer = null; resumeVoice(); }
            else if (tab == 4 && !tripScreenState.isLocked()) { tab = 0; render(); resumeVoice(); }
            else { resumeVoice(); toast("Окно уже закрыто"); }
        } else if (action.equals("scroll")) {
            ScrollView scroll = orderDetailsDialog != null ? detailScroll : currentSheet != null ? null : contentScroll;
            if (scroll != null) scroll.smoothScrollBy(0, (int)(scroll.getHeight() * .75) * ("up".equals(plan.optString("direction")) ? -1 : 1));
            else toast("Этот экран не прокручивается");
            resumeVoice();
        } else if (action.equals("notifications")) {
            boolean enabled = plan.optBoolean("enabled");
            if (enabled != notificationsEnabled()) toggleNotifications();
            else toast(enabled ? "Уведомления уже включены" : "Уведомления уже выключены");
            resumeVoice();
        } else if (action.equals("current_zone") || action.equals("trip_info") || action.equals("help")) {
            showVoiceInformation(plan.optString("speech_text", "Уточните вопрос."));
        } else showVoiceInformation("Не удалось определить действие. Повторите запрос.");
        if (!orderSubmitting && !tripSkipping && !audioPending && player == null) {
            voiceActionFeedback = ""; resumeVoice();
        }
    }

    private void showVoiceInformation(String message) {
        if (isRecorded()) { toast(message); resumeVoice(); return; }
        toast(message);
        if (api == null || !visible || smartDialog != null) { resumeVoice(); return; }
        stopSpeechPlayback(); holdVoice(message); audioPending = true;
        final int attempt = ++audioGeneration; final ApiClient client = api;
        work(() -> client.audio(obj("text", message)), wav -> {
            if (attempt != audioGeneration || client != api || smartDialog != null) return;
            try {
                releaseAudio(); audioFile = File.createTempFile("ui-voice-", ".wav", getCacheDir());
                try (FileOutputStream stream = new FileOutputStream(audioFile)) { stream.write(wav); }
                MediaPlayer media = new MediaPlayer(); player = media;
                media.setAudioAttributes(new AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_ASSISTANT)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build());
                media.setDataSource(audioFile.getAbsolutePath());
                media.setOnPreparedListener(p -> { if (player == p && attempt == audioGeneration) { audioPending = false; p.start(); } });
                media.setOnCompletionListener(p -> { if (player == p && attempt == audioGeneration) { stopSpeechPlayback(); resumeVoice(); } });
                media.setOnErrorListener((p, what, extra) -> { if (player == p && attempt == audioGeneration) { stopSpeechPlayback(); resumeVoice(); } return true; });
                media.prepareAsync();
            } catch (Exception error) { stopSpeechPlayback(); resumeVoice(); }
        }, error -> { if (attempt == audioGeneration) { stopSpeechPlayback(); resumeVoice(); } });
    }
    private void finishVoiceAction() {
        String message = voiceActionFeedback; voiceActionFeedback = "";
        if (!message.isEmpty()) showVoiceInformation(message);
    }

    /** Only an accepted trip or a deliberately selected order is context for a spoken question. */
    private JSONObject voiceOrderContext() {
        if (isRecorded() && currentTripOrder() != null) return currentTripOrder();
        for (int i = 0; i < orders.length(); i++) {
            JSONObject item = orders.optJSONObject(i);
            if (item != null && "accepted".equals(item.optString("status"))) return item;
        }
        return selectedOrder.isEmpty() ? null : findOrder(selectedOrder);
    }

    private void showAssistant(JSONObject selected) {
        LinearLayout panel = column(); panel.setPadding(dp(22), dp(18), dp(22), dp(24));
        sheetHeading(panel, "Эй, драйви", "Скажите «Эй, драйви», затем команду или вопрос: «Предложи первому выгодному заказу 200 рублей», «Прими первый заказ», «В каком мы районе?»");
        if (selected != null) selectedOrder = selected.optString("order_id");
        voicePanelStatus = text("", 19, CYAN, true); voicePanelStatus.setId(R.id.voice_panel_status);
        voicePanelStatus.setPadding(0, dp(12), 0, dp(12)); panel.addView(voicePanelStatus);
        voiceTranscript = text("", 15, TEXT, false); voiceTranscript.setId(R.id.voice_transcript);
        voiceTranscript.setPadding(0, dp(4), 0, dp(12)); panel.addView(voiceTranscript);
        paragraph(panel, "Можно открыть заказ, предложить свою или AI-ставку, завершить поездку, перейти в доходы, прокрутить ленту и узнать свой район. «Первый выгодный» — первая карточка с пометкой «Выгодный» в показанном списке. Говорите по одной команде. В открытой карточке можно сказать «Прими этот заказ».", TEXT);
        paragraph(panel, "Микрофон работает, пока приложение открыто, голос включён и Android разрешает запись. Звук для распознавания передаётся вашему компьютеру. Смарт-уведомление сначала озвучивает заказ, затем принимает голосовой ответ. При отправке заказа и прослушивании рекомендаций распознавание приостановлено. Во время звонка в Discord или другом приложении Android может отключить нам микрофон. После его освобождения помощник возобновит работу.", MUTED);
        voiceToggle = button("", SURFACE, TEXT, v -> {
            if (voiceEnabled) {
                voiceEnabled = false; preferences.edit().putBoolean("voice_enabled", false).apply();
                if (!voiceUiPending) voiceUiContext = null;
                handler.removeCallbacks(voiceRetry); voice.stop(); updateVoiceViews();
            } else enableVoice();
        }); voiceToggle.setId(R.id.voice_toggle); panel.addView(voiceToggle);
        TextView retry = button("Повторить подключение микрофона", CARD, CYAN, v -> {
            voice.stop(); stopSpeechPlayback(); voiceBusy = false; enableVoice();
        }); retry.setId(R.id.voice_retry); panel.addView(retry);
        paragraph(panel, "Или выберите действие", MUTED);
        String[] labels = {"Где ждать поблизости", "Когда выйти и закончить", "Выгодные заказы", "Какую ставку предложить", "Куда после высадки", "Пора ли сделать перерыв", "Итог дня"};
        String[] actions = {"waiting_zone", "shift_plan", "orders", "bid", "after_dropoff", "break", "daily_report"};
        for (int i = 0; i < labels.length; i++) {
            final int index = i;
            panel.addView(button(labels[i], SURFACE, TEXT, v -> {
                JSONObject order = selected != null ? selected : selectedOrFirst();
                if (actions[index].equals("after_dropoff")) askAfterDropoff(order);
                else if (actions[index].equals("bid") && order == null) toast("Для ставки нужен доступный заказ");
                else if (actions[index].equals("bid") && selected == null) chooseBidOrder();
                else ask(actions[index], labels[index], order);
            }));
        }
        openSheet(panel); sheetVoiceOrderId = selected == null ? "" : selected.optString("order_id");
        voiceBusy = false; updateVoiceViews(); ensureVoiceStarted(false);
    }
    private JSONObject selectedOrFirst() {
        JSONObject fallback = null;
        for (int i = 0; i < orders.length(); i++) { JSONObject item = orders.optJSONObject(i); if (item == null) continue; if (fallback == null) fallback = item;
            if (item.optString("order_id").equals(selectedOrder) || item.optString("status").equals("accepted")) return item; }
        return fallback;
    }
    private void chooseBidOrder() {
        holdVoice("Выберите заказ для ставки");
        JSONArray available = new JSONArray();
        for (int i = 0; i < orders.length(); i++) { JSONObject item = orders.optJSONObject(i); if (item != null && "open".equals(item.optString("status", "open"))) available.put(item); }
        if (available.length() == 0) { toast("Нет доступного заказа для ставки"); resumeVoice(); return; }
        String[] labels = new String[available.length()];
        for (int i = 0; i < labels.length; i++) { JSONObject item = available.optJSONObject(i); labels[i] = money(item.optDouble("offered_price")) + " • " + item.optString("from_label"); }
        new AlertDialog.Builder(this).setTitle("Для какого заказа?").setItems(labels, (dialog, which) -> ask("bid", "Какую цену предложить?", available.optJSONObject(which)))
                .setNegativeButton("Отмена", (dialog, which) -> resumeVoice()).setOnCancelListener(dialog -> resumeVoice()).show();
    }
    private void chooseDropoff() {
        holdVoice("Уточните место высадки");
        JSONObject context = voiceOrderContext();
        if (context != null && "accepted".equals(context.optString("status"))) { askAfterDropoff(context); return; }
        String[] labels = new String[orders.length() + 1];
        labels[0] = "Уже высадил в текущем районе " + session.optString("zone", "1");
        for (int i = 0; i < orders.length(); i++) {
            JSONObject item = orders.optJSONObject(i);
            labels[i + 1] = item == null ? "Заказ" : "После поездки до «" + item.optString("to_label") + "»";
        }
        new AlertDialog.Builder(this).setTitle("Где планируется высадка?")
                .setItems(labels, (dialog, which) -> {
                    if (which == 0) requestAdvice(obj("action", "after_dropoff", "text", "Куда поехать после высадки?",
                            "dropoff_zone", session.optString("zone", "1"), "dropoff_ts", session.optString("simulated_at"), "max_travel_minutes", 15));
                    else askAfterDropoff(orders.optJSONObject(which - 1));
                }).setNegativeButton("Отмена", (dialog, which) -> resumeVoice()).setOnCancelListener(dialog -> resumeVoice()).show();
    }
    private void ask(String action, String text, JSONObject order) {
        if (isRecorded()) { submitRecordedCommand(text, "button", "", order, action); return; }
        if (!requireConnection()) return;
        JSONObject body = obj("action", action, "text", text);
        if (order != null) { put(body, "order_id", order.optString("order_id")); selectedOrder = order.optString("order_id"); }
        if (action.equals("auto") && order != null && "accepted".equals(order.optString("status"))) {
            JSONObject destination = dropoffRequest(order);
            put(body, "dropoff_zone", destination.optString("dropoff_zone"));
            put(body, "dropoff_ts", destination.optString("dropoff_ts"));
        }
        if (action.equals("waiting_zone")) put(body, "max_travel_minutes", 15);
        requestAdvice(body);
    }
    private void askAfterDropoff(JSONObject order) {
        requestAdvice(dropoffRequest(order));
    }
    private JSONObject dropoffRequest(JSONObject order) {
        String zone = order != null ? order.optString("to_zone", session.optString("zone", "1")) : session.optString("last_dropoff_zone", session.optString("zone", "1"));
        if (zone.equals("null") || zone.isEmpty()) zone = session.optString("zone", "1");
        String at = session.optString("simulated_at");
        try { LocalDateTime parsed = LocalDateTime.parse(at.substring(0,19).replace(' ', 'T'));
            double pickup = order == null ? 0 : order.optDouble("pickup_minutes", order.optDouble("pickup_km", 0) / 25.0 * 60.0);
            long minutes = order == null ? 0 : (long)Math.ceil(order.optDouble("trip_minutes", 15) + pickup);
            at = parsed.plusMinutes(minutes).format(DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss")); }
        catch (Exception ignored) { }
        String exact = order == null ? "" : order.optString("estimated_dropoff_ts", "");
        if (!exact.isEmpty() && !exact.equals("null")) at = exact;
        return obj("action", "after_dropoff", "text", "Куда поехать после высадки?", "dropoff_zone", zone, "dropoff_ts", at, "max_travel_minutes", 15);
    }
    private void requestAdvice(JSONObject body) {
        if (isRecorded()) {
            JSONObject target = findOrder(body.optString("order_id"));
            if (target == null && "after_dropoff".equals(body.optString("action"))) target = currentTripOrder();
            submitRecordedCommand(body.optString("text"), "button", "", target, body.optString("action"), body); return;
        }
        if (!requireConnection()) return;
        String contextOrder = body.optString("order_id", session.optString("active_order_id"));
        TripTrace trace = tripTrace("assistant", contextOrder);
        holdVoice("Рассчитываем рекомендацию • распознавание на паузе");
        LinearLayout loading = column(); loading.setPadding(dp(24), dp(30), dp(24), dp(30));
        sheetHeading(loading, "Рассчитываем рекомендацию", "Учитываем спрос, район и время"); openSheet(loading);
        Dialog pending = currentSheet; ApiClient client = api;
        workOn(executor, trace, () -> client.traced(trace).post("/me/assistant", body), result -> {
            if (pending.isShowing()) showResult(result, body, trace);
            else if (trace != null) trace.mark("response_discarded", "Окно запроса закрыто");
        }, error -> {
            if (!pending.isShowing()) return;
            LinearLayout failed = column(); failed.setPadding(dp(24), dp(24), dp(24), dp(24));
            sheetHeading(failed, "Не удалось получить ответ", readable(error));
            failed.addView(button("Повторить", CYAN, CARD, v -> requestAdvice(body))); failed.addView(button("Другой вопрос", SURFACE, TEXT, v -> showAssistant(null))); openSheet(failed); resumeVoice();
        });
    }

    private void showResult(JSONObject result, JSONObject request, TripTrace trace) {
        if (smartDialog != null) return;
        JSONArray shownOrders = new JSONArray();
        holdVoice("Готовим голосовой ответ • распознавание на паузе");
        LinearLayout panel = column(); panel.setId(R.id.assistant_result); panel.setPadding(dp(22), dp(20), dp(22), dp(24));
        String action = result.optString("action", request.optString("action"));
        String title = action.equals("clarify") ? "Уточните запрос" : action.equals("shift_plan") ? "План смены" : action.equals("break") ? "Ритм работы" : action.equals("daily_report") ? "Итог дня" : action.equals("orders") ? "Выгодные заказы" : action.equals("bid") || result.has("recommended_price") ? "Рекомендуемая ставка" : action.equals("after_dropoff") ? "После высадки" : "Где ждать заказ";
        sheetHeading(panel, title, result.optString("speech_text", "Рекомендация рассчитана"));
        if ("auto".equals(request.optString("action"))) paragraph(panel, "Ваш вопрос: «" + request.optString("text") + "»", MUTED);
        if (isRecorded() && !result.optBoolean("available", true)) {
            // The server's short answer explains the missing evidence; do not fabricate metric cards.
        } else if (action.equals("clarify")) {
            JSONObject routing = result.optJSONObject("routing");
            JSONArray candidates = routing == null ? null : routing.optJSONArray("candidates");
            if (candidates != null) for (int i = 0; i < Math.min(3, candidates.length()); i++) {
                JSONObject candidate = candidates.optJSONObject(i); if (candidate == null) continue;
                String proposed = candidate.optString("action"), label = candidate.optString("label", "Выбрать действие");
                panel.addView(button(label, SURFACE, CYAN, v -> {
                    stopSpeechPlayback();
                    if (proposed.equals("bid")) { holdVoice("Выберите заказ для ставки"); chooseBidOrder(); }
                    else if (proposed.equals("after_dropoff")) { closeSheet(); chooseDropoff(); }
                    else ask(proposed, label, voiceOrderContext());
                }));
            }
            panel.addView(button("Все действия помощника", SURFACE, TEXT, v -> showAssistant(null)));
            paragraph(panel, "Можно задать новый вопрос после слов «Эй, драйви».", MUTED);
        } else if (result.has("recommended_zone") && !result.isNull("recommended_zone")) {
            JSONArray options = result.optJSONArray("alternatives");
            if (options != null) for (int i = 0; i < Math.min(4, options.length()); i++) {
                JSONObject option = options.optJSONObject(i); if (option == null) continue;
                LinearLayout card = card(panel); LinearLayout top = row();
                top.addView(text("Район " + option.optString("zone"), 20, i == 0 ? CYAN : TEXT, true), new LinearLayout.LayoutParams(0, -2, 1));
                top.addView(text("≈ " + money(option.optDouble("estimated_revenue_next_hour", option.optDouble("estimated_net_next_hour"))), 20, i == 0 ? LIME : TEXT, true)); card.addView(top);
                paragraph(card, option.optDouble("travel_minutes") == 0 ? "Остаться здесь • за следующий час" : Math.round(option.optDouble("travel_minutes")) + " мин переезда • за следующий час", MUTED);
            }
        } else if (action.equals("shift_plan")) {
            LinearLayout card = card(panel);
            if (result.has("suggested_start") && !result.isNull("suggested_start")) metric(card, "Начало", compactDate(result.optString("suggested_start")));
            if (result.has("suggested_finish") && !result.isNull("suggested_finish")) metric(card, "Окончание", compactDate(result.optString("suggested_finish")));
            if (result.has("starting_zone") && !result.isNull("starting_zone")) metric(card, "Начать в районе", result.optString("starting_zone"));
            double shiftRevenue = result.optDouble("estimated_revenue", result.optDouble("estimated_net"));
            if (Double.isFinite(shiftRevenue)) metric(card, "Расчётная выручка", money(shiftRevenue));
            JSONArray breaks = result.optJSONArray("breaks"); if (breaks != null) for (int i = 0; i < breaks.length(); i++) { JSONObject pause = breaks.optJSONObject(i); metric(card, "Перерыв", time(pause.optString("start")) + "–" + time(pause.optString("end"))); }
        } else if (result.has("recommended_price")) {
            LinearLayout card = card(panel);
            JSONObject pricedOrder = findOrder(request.optString("order_id"));
            if (pricedOrder != null) metric(card, "Цена пассажира", money(pricedOrder.optDouble("offered_price")));
            metric(card, "Ставка AI", optionalMoney(result, "recommended_price"));
            if (Double.isFinite(result.optDouble("minimum_economic_price"))) metric(card, "Минимальная ставка", money(result.optDouble("minimum_economic_price")));
            JSONObject recommended = result.optJSONObject("recommended");
            if (recommended != null) { metric(card, "Оценка принятия", Math.round(recommended.optDouble("acceptance_probability") * 100) + "%"); metric(card, "Выручка при завершении", money(recommended.optDouble("revenue_if_completed", recommended.optDouble("net_if_completed")))); }
            JSONObject passenger = result.optJSONObject("passenger_context");
            if (passenger != null && !isRecorded()) paragraph(card, passenger.optInt("resolved_bids") >= 8 ? "Учтена накопленная история пассажира" : "Пока используется общая модель пассажиров", MUTED);
            if (!result.isNull("recommended_price") && result.has("recommended_price")) {
                JSONObject order = findOrder(request.optString("order_id"));
                if (order != null) panel.addView(button("Предложить " + money(result.optDouble("recommended_price")), CYAN, CARD, v -> { closeSheet(); acceptOrder(order, result.optDouble("recommended_price")); }));
            }
            paragraph(panel, isRecorded() ? "Принятие ставки моделируется в демонстрации. Реальный ответ пассажира в записи неизвестен."
                    : "Вероятность — оценка модели. В демонстрации принятие предложения моделируется.", MUTED);
        } else if (action.equals("break")) {
            JSONObject activity = result.optJSONObject("activity"); LinearLayout card = card(panel);
            if (activity != null) {
                if (isRecorded()) metric(card, "Наблюдаемый фрагмент", duration(activity.optDouble("active_minutes")));
                else { metric(card, "Активная работа", duration(activity.optDouble("active_minutes"))); metric(card, "Без перерыва", duration(activity.optDouble("continuous_active_minutes"))); }
            }
            metric(card, "Длительность перерыва", result.optInt("break_minutes", 30) + " мин");
            if (!isRecorded() && !"on_trip".equals(session.optString("status"))) panel.addView(button("Начать перерыв", SURFACE, CYAN, v -> { closeSheet(); mutate("/demo/state", obj("status", "break"), value -> refresh()); }));
        } else if (action.equals("daily_report")) {
            LinearLayout card = card(panel); metric(card, "Поездок", result.optString("completed_rides")); metric(card, "Выручка", money(result.optDouble("gross_revenue")));
            if (!isRecorded()) {
                metric(card, "Расчётная возможность", optionalMoney(result, "modeled_extra_opportunity_vs_staying"));
                paragraph(panel, "Расчётная возможность сравнивает сценарии ожидания и переезда. Реальная прибавка заработка без контрольного сравнения неизвестна.", MUTED);
            } else paragraph(panel, "Итоги ваших демонстрационных действий; это не исторический доход водителя.", MUTED);
        } else if (action.equals("orders")) {
            JSONArray offers = result.optJSONArray("orders");
            if (offers != null) for (int i = 0; i < Math.min(5, offers.length()); i++) {
                JSONObject offer = offers.optJSONObject(i); if (offer == null) continue;
                JSONObject matchingOrder = findOrder(offer.optString("order_id"));
                JSONObject order = offer.has("ai_recommended_price") ? offer : matchingOrder != null ? matchingOrder : offer;
                try { JSONObject shown = new JSONObject(order.toString()); put(shown, "profitable", offer.optBoolean("profitable")); shownOrders.put(shown); }
                catch (Exception ignored) { }
                LinearLayout card = card(panel); card.setContentDescription("Выгодный заказ " + offer.optString("order_id"));
                route(card, "А", order.optString("from_label", "Район " + offer.optString("from_zone")), CYAN);
                route(card, "Б", order.optString("to_label", "Район " + offer.optString("to_zone")), LIME);
                metric(card, "Цена пассажира", money(offer.optDouble("offered_price")));
                priceComparison(card, order);
                double orderRevenue = offer.optDouble("estimated_revenue", offer.optDouble("estimated_net"));
                double hourlyRevenue = offer.optDouble("estimated_revenue_per_busy_hour", offer.optDouble("estimated_net_per_busy_hour"));
                if (Double.isFinite(orderRevenue)) metric(card, "Выручка", money(orderRevenue));
                if (Double.isFinite(hourlyRevenue)) metric(card, "На занятый час", money(hourlyRevenue));
                card.addView(text(offer.optBoolean("profitable") ? "Выгодный" : "Обычный заказ", 13, offer.optBoolean("profitable") ? LIME : MUTED, false));
                orderActions(card, order);
            }
        }
        TextView audio = button("▶  Прослушать ответ", SURFACE, CYAN, null);
        audio.setId(R.id.audio_play);
        JSONObject speech = obj("text", result.optString("speech_text", "Рекомендация рассчитана"));
        if (!isRecorded()) panel.addView(audio);
        if (!isRecorded() && result.has("recommendation_id")) panel.addView(button("Учесть рекомендацию", CYAN, CARD, v -> {
            mutate("/me/recommendations/" + result.optString("recommendation_id") + "/feedback", obj("decision", "accepted"), value -> { v.setEnabled(false); ((TextView)v).setText("Рекомендация отмечена"); });
        }));
        TextView details = text("", 12, MUTED, false); details.setVisibility(View.GONE); details.setPadding(0, dp(10), 0, dp(10));
        StringBuilder all = new StringBuilder();
        for (String key : new String[]{"warnings", "assumptions", "limitations"}) { JSONArray values = result.optJSONArray(key); if (values != null) for (int i = 0; i < values.length(); i++) {
            String note = values.optString(i);
            if (showAdviceNote(note)) all.append("• ").append(note).append("\n\n");
        } }
        String warning = session.optString("model_warning"); if (!warning.isEmpty() && !warning.equals("null") && showAdviceNote(warning)) all.append(warning);
        if (all.length() == 0) all.append("Прогноз основан на исторических данных и текущем состоянии города.");
        details.setText(all.toString()); panel.addView(button("Как рассчитано и ограничения", CARD, MUTED, v -> details.setVisibility(details.getVisibility() == View.VISIBLE ? View.GONE : View.VISIBLE))); panel.addView(details);
        panel.addView(button("Готово", SURFACE, TEXT, v -> closeSheet())); openSheet(panel);
        sheetVoiceOrders = action.equals("orders") ? shownOrders : null;
        sheetVoiceAdviceViewId = isRecorded() && sheetVoiceOrders != null
                ? ConnectionIdentity.clean(result.optString("advice_view_id")) : "";
        sheetVoiceOrderId = request.optString("order_id", "");
        JSONObject selected = findOrder(sheetVoiceOrderId);
        if (selected != null && result.has("recommended_price")) {
            try {
                sheetVoiceSelectedOrder = new JSONObject(selected.toString());
                put(sheetVoiceSelectedOrder, "ai_recommended_price", result.opt("recommended_price"));
            } catch (Exception ignored) { sheetVoiceSelectedOrder = null; }
        }
        Dialog resultSheet = currentSheet;
        long closeDelay = resultDisplayMillis(action);
        if (isRecorded()) {
            recordedResultSheet = resultSheet; recordedResultCloseDelay = closeDelay;
            // After natural recording end the server returns a text-only answer, with no pending audio.
            if (recordedResultUtterance.isEmpty()) scheduleSheetClose(resultSheet, closeDelay);
            return; // The serial recorded queue owns audio and the actual completion milestone.
        }
        audio.setOnClickListener(v -> playAudio(speech, audio, trace, resultSheet, closeDelay));
        if (currentSheet != null && currentSheet.getWindow() != null)
            markViewFrame(trace, "response_shown", currentSheet.getWindow().getDecorView());
        playAudio(speech, audio, trace, resultSheet, closeDelay);
    }

    private JSONObject findOrder(String id) {
        if (isRecorded() && recordedActiveOrder != null && id.equals(recordedActiveOrder.optString("order_id"))) return recordedActiveOrder;
        if (isRecorded() && queuedOrder != null && id.equals(queuedOrder.optString("order_id"))) return queuedOrder;
        for (int i = 0; i < orders.length(); i++) { JSONObject item = orders.optJSONObject(i); if (item != null && item.optString("order_id").equals(id)) return item; }
        if (isRecorded()) for (int i = 0; i < recordedNotifications.length(); i++) {
            JSONObject notice = recordedNotifications.optJSONObject(i);
            JSONObject item = notice == null ? null : notice.optJSONObject("order");
            if (item != null && item.optString("order_id").equals(id)) return item;
        }
        return null;
    }
    private static boolean showAdviceNote(String value) {
        String text = value.toLowerCase(RU);
        // Older servers can still include obsolete cost assumptions in metadata.
        return !text.contains("расход") && !text.contains("комисси") && !text.contains("cost");
    }

    private static long resultDisplayMillis(String action) {
        if (action.equals("daily_report")) return 8000;
        return action.equals("waiting_zone") || action.equals("shift_plan")
                || action.equals("after_dropoff") || action.equals("break") ? 5000 : 0;
    }

    private void cancelSheetClose() {
        if (sheetAutoClose != null) handler.removeCallbacks(sheetAutoClose);
        sheetAutoClose = null;
    }

    private void scheduleSheetClose(Dialog dialog, long delayMillis) {
        if (dialog == null || currentSheet != dialog || !dialog.isShowing()) return;
        cancelSheetClose();
        if (delayMillis <= 0) return;
        sheetAutoClose = () -> {
            if (currentSheet == dialog && dialog.isShowing()) closeSheet();
        };
        handler.postDelayed(sheetAutoClose, delayMillis);
    }
    private void finishResponseAudio(Dialog sheet, TextView button, long closeDelay, boolean retry) {
        if (currentSheet != sheet || !sheet.isShowing()) return;
        stopSpeechPlayback();
        button.setEnabled(true);
        button.setText(retry ? "▶  Повторить озвучивание" : "▶  Прослушать ответ");
        scheduleSheetClose(sheet, closeDelay);
        resumeVoice();
    }

    private void playAudio(JSONObject request, TextView button, TripTrace trace, Dialog sheet, long closeDelay) {
        if (sheet == null || sheet != currentSheet || !sheet.isShowing()) return;
        // Loading and playback never consume the time reserved for reading the result.
        cancelSheetClose();
        if (player != null || audioPending) { finishResponseAudio(sheet, button, closeDelay, false); return; }
        holdVoice("Голосовой ответ • распознавание на паузе");
        audioPending = true;
        final int attempt = ++audioGeneration;
        button.setEnabled(false); button.setText("Готовим голосовой ответ…"); ApiClient client = api;
        if (trace != null) trace.mark("speech_requested", "");
        work(() -> client.traced(trace).audio(request), wav -> {
            if (attempt != audioGeneration || sheet != currentSheet || !sheet.isShowing()) return;
            try {
                releaseAudio(); File file = File.createTempFile("assistant-", ".wav", getCacheDir()); audioFile = file;
                try (FileOutputStream stream = new FileOutputStream(file)) { stream.write(wav); }
                player = new MediaPlayer(); player.setAudioAttributes(new AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_ASSISTANT).setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build());
                player.setDataSource(file.getAbsolutePath());
                player.setOnPreparedListener(media -> { if (player == media && attempt == audioGeneration && sheet == currentSheet && sheet.isShowing()) {
                    audioPending = false; media.start();
                    if (trace != null) trace.mark("speech_started", "");
                    button.setEnabled(true); button.setText("■  Остановить");
                } });
                player.setOnCompletionListener(media -> {
                    if (player != media || attempt != audioGeneration) return;
                    if (trace != null) trace.mark("speech_finished", "");
                    finishResponseAudio(sheet, button, closeDelay, false);
                });
                player.setOnErrorListener((media, what, extra) -> { if (player != media || attempt != audioGeneration) return true; finishResponseAudio(sheet, button, closeDelay, true); toast("Не удалось воспроизвести звук"); return true; });
                player.prepareAsync();
            } catch (Exception error) { finishResponseAudio(sheet, button, closeDelay, true); toast(readable(error)); }
        }, error -> {
            if (attempt != audioGeneration || sheet != currentSheet || !sheet.isShowing()) return;
            finishResponseAudio(sheet, button, closeDelay, true);
            toast("Озвучивание недоступно: " + readable(error));
        });
    }
    private void releaseAudio() { if (player != null) { player.release(); player = null; } if (audioFile != null) { audioFile.delete(); audioFile = null; } }
    private void stopSpeechPlayback() { audioGeneration++; audioPending = false; smartPreparedAudio = null; releaseAudio(); }
    private void closeSheet() { dismissSheet(); resumeVoice(); }
    private void dismissSheet() {
        cancelSheetClose();
        sheetVoiceOrders = null; sheetVoiceAdviceViewId = ""; sheetVoiceOrderId = ""; sheetVoiceSelectedOrder = null;
        Dialog previous = currentSheet; currentSheet = null;
        sheetVoiceIndicator = null;
        if (previous != null) previous.dismiss();
        stopSpeechPlayback();
    }
    private void openSheet(LinearLayout panel) {
        dismissSheet(); Dialog dialog = new Dialog(this); dialog.requestWindowFeature(Window.FEATURE_NO_TITLE);
        LinearLayout wrapper = column(); wrapper.setBackground(background(BG, 22, 0)); wrapper.setPadding(dp(8), dp(8), dp(8), 0);
        sheetVoiceIndicator = new VoiceIndicator(true);
        wrapper.addView(sheetVoiceIndicator, new LinearLayout.LayoutParams(-1, -2));
        ScrollView scroll = new ScrollView(this); scroll.setFillViewport(false); scroll.addView(panel);
        wrapper.addView(scroll, new LinearLayout.LayoutParams(-1, 0, 1)); dialog.setContentView(wrapper);
        Window window = dialog.getWindow(); if (window != null) { window.setBackgroundDrawableResource(android.R.color.transparent); window.addFlags(WindowManager.LayoutParams.FLAG_DIM_BEHIND); window.setDimAmount(.55f); window.setGravity(Gravity.BOTTOM); window.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE); }
        currentSheet = dialog; dialog.setOnDismissListener(d -> {
            if (currentSheet != dialog) return;
            cancelSheetClose();
            currentSheet = null;
            sheetVoiceOrders = null; sheetVoiceAdviceViewId = ""; sheetVoiceOrderId = ""; sheetVoiceSelectedOrder = null;
            sheetVoiceIndicator = null;
            stopSpeechPlayback(); resumeVoice();
        }); dialog.show();
        if (window != null) { int height = Math.min(dp(720), (int)(getResources().getDisplayMetrics().heightPixels * .88)); window.setLayout(-1, height); }
        updateVoiceViews();
    }
    private void sheetHeading(LinearLayout parent, String title, String subtitle) {
        View handle = new View(this); handle.setBackground(background(MUTED, 2, 0)); LinearLayout.LayoutParams hp = new LinearLayout.LayoutParams(dp(38), dp(4)); hp.gravity = Gravity.CENTER_HORIZONTAL; hp.bottomMargin = dp(20); parent.addView(handle, hp);
        parent.addView(text(title, 25, TEXT, true)); paragraph(parent, subtitle, TEXT);
    }

    private boolean requireConnection() { if (connected && api != null) return true; showConnection(true); return false; }
    private String readable(Exception error) {
        if (error instanceof ApiClient.ApiException) return error.getMessage();
        if (error instanceof java.net.SocketTimeoutException) return "Сервер отвечает слишком долго. Проверьте соединение и повторите запрос.";
        if (error instanceof java.net.ConnectException || error instanceof java.net.UnknownHostException || error instanceof java.net.NoRouteToHostException) return "Не удалось связаться с компьютером. Проверьте IP, общую Wi-Fi сеть и запущенный демосервер.";
        return error.getMessage() == null ? "Ошибка соединения с сервером" : error.getMessage();
    }
    private void showError(String message) {
        if (smartDialog != null) { setSmartVoiceState("Ответ на заказ", message, false); return; }
        new AlertDialog.Builder(this).setTitle("Не удалось выполнить действие").setMessage(message).setPositiveButton("Понятно", null).show();
    }
    private void toast(String message) { Toast.makeText(this, message, Toast.LENGTH_SHORT).show(); }
    private int dp(float value) { return Math.round(value * getResources().getDisplayMetrics().density); }
    private LinearLayout column() { LinearLayout view = new LinearLayout(this); view.setOrientation(LinearLayout.VERTICAL); return view; }
    private LinearLayout row() { LinearLayout view = new LinearLayout(this); view.setOrientation(LinearLayout.HORIZONTAL); view.setGravity(Gravity.CENTER_VERTICAL); return view; }
    private TextView text(String value, int size, int color, boolean bold) { TextView view = new TextView(this); view.setText(value); view.setTextSize(size); view.setTextColor(color); view.setIncludeFontPadding(false); if (bold) view.setTypeface(Typeface.DEFAULT, Typeface.BOLD); return view; }
    private GradientDrawable background(int color, int radius, int stroke) { GradientDrawable shape = new GradientDrawable(); shape.setColor(color); shape.setCornerRadius(dp(radius)); if (stroke != 0) shape.setStroke(dp(1), stroke); return shape; }
    private TextView button(String label, int background, int foreground, View.OnClickListener listener) { TextView button = text(label, 14, foreground, true); button.setGravity(Gravity.CENTER); button.setPadding(dp(12), dp(13), dp(12), dp(13)); button.setMinHeight(dp(48)); button.setBackground(background(background, 12, 0)); button.setClickable(true); button.setFocusable(true); button.setContentDescription(label); if (listener != null) button.setOnClickListener(listener); LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, -2); lp.setMargins(0, dp(6), 0, dp(2)); button.setLayoutParams(lp); return button; }
    private TextView chip(String label, int color, int foreground) { TextView chip = text(label, 11, foreground, true); chip.setPadding(dp(7), dp(4), dp(7), dp(4)); chip.setBackground(background(color, 3, 0)); return chip; }
    private EditText input(String hint, String value) { EditText field = new EditText(this); field.setTextColor(TEXT); field.setHintTextColor(MUTED); field.setTextSize(16); field.setSingleLine(true); field.setHint(hint); field.setContentDescription(hint); field.setText(value); field.setPadding(dp(12), dp(12), dp(12), dp(12)); field.setBackground(background(CARD, 10, SURFACE)); LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, -2); lp.setMargins(0, dp(8), 0, dp(4)); field.setLayoutParams(lp); return field; }
    private LinearLayout card(LinearLayout parent) { LinearLayout card = column(); card.setPadding(dp(14), dp(14), dp(14), dp(12)); card.setBackground(background(CARD, 12, 0)); LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, -2); lp.setMargins(0, 0, 0, dp(10)); parent.addView(card, lp); return card; }
    private void paragraph(LinearLayout parent, String value, int color) { TextView view = text(value, 14, color, false); view.setLineSpacing(dp(3), 1); view.setPadding(0, dp(10), 0, dp(12)); parent.addView(view); }
    private void space(LinearLayout parent, int height) { parent.addView(new View(this), new LinearLayout.LayoutParams(1, dp(height))); }
    private void addEqual(LinearLayout row, View child) { LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(0, -2, 1); lp.setMargins(dp(3), dp(8), dp(3), 0); row.addView(child, lp); }
    private void route(LinearLayout parent, String letter, String address, int color) { LinearLayout row = row(); row.setPadding(0, dp(3), 0, dp(3)); TextView marker = text(letter, 13, CARD, true); marker.setGravity(Gravity.CENTER); marker.setBackground(background(color, 12, 0)); row.addView(marker, new LinearLayout.LayoutParams(dp(21), dp(21))); TextView label = text(address, 16, TEXT, false); label.setPadding(dp(8), 0, 0, 0); label.setMaxLines(2); row.addView(label, new LinearLayout.LayoutParams(0, -2, 1)); parent.addView(row); }
    private void metric(LinearLayout parent, String label, String value) { LinearLayout row = row(); row.setPadding(0, dp(8), 0, dp(8)); row.addView(text(label, 13, MUTED, false), new LinearLayout.LayoutParams(0, -2, 1)); TextView right = text(value, 15, TEXT, true); right.setGravity(Gravity.END); row.addView(right, new LinearLayout.LayoutParams(0, -2, 1)); parent.addView(row); }
    private View iconButton(String symbol, String description, int id, View.OnClickListener listener) { FrameLayout button = new FrameLayout(this); button.setId(id); button.setContentDescription(description); button.setFocusable(true); Icon icon = new Icon(symbol, TEXT); button.addView(icon, new FrameLayout.LayoutParams(dp(27), dp(27), Gravity.CENTER)); button.setOnClickListener(listener); return button; }
    private static JSONObject obj(Object... values) { JSONObject object = new JSONObject(); for (int i = 0; i < values.length; i += 2) put(object, (String)values[i], values[i + 1]); return object; }
    private static void put(JSONObject object, String key, Object value) { try { object.put(key, value); } catch (Exception error) { throw new IllegalArgumentException(error); } }
    private static String money(double value) {
        if (Double.isNaN(value) || Double.isInfinite(value)) return "—";
        BigDecimal rounded = BigDecimal.valueOf(value).setScale(2, RoundingMode.HALF_UP);
        return String.format(RU, rounded.stripTrailingZeros().scale() <= 0 ? "%,.0f ₽" : "%,.2f ₽", rounded);
    }
    private static String optionalMoney(JSONObject object, String key) {
        double value = object.optDouble(key, Double.NaN);
        return Double.isFinite(value) ? money(value) : "Нет оценки";
    }

    /** Never display orders from the previous pairing or from a mixed simulation snapshot. */
    private void clearSessionViews() {
        if (recordedSpeech != null) recordedSpeech.stop();
        recordedActiveOrder = null; recordedResultSheet = null; recordedResultUtterance = "";
        recordedReplyId = ""; recordedSnapshot = ""; recordedPolling = false; recordedCommandPending = false;
        recordedNotifications = new JSONArray(); detailRecordedNotification = "";
        connected = false; errorText = "";
        tripScreenState.reset(); pendingTripOrder = null; pendingTripTrace = null; activeTripView = null;
        voice.stop(); stopSpeechPlayback();
        if (orderDialog != null) orderDialog.dismiss();
        closeOrderDetails(); closeSmartOffer(); dismissSheet();
        session = new JSONObject(); orders = new JSONArray(); income = new JSONObject(); queuedOrder = null; selectedOrder = ""; ordersSimulatedAt = "";
        if (drawer != null) { root.removeView(drawer); drawer = null; }
    }
    private static String number(double value, int decimals) { if (Double.isNaN(value)) return "—"; return String.format(RU, "%." + decimals + "f", value); }
    private static String duration(double minutes) { return ((int)minutes / 60) + " ч " + ((int)minutes % 60) + " мин"; }
    private static String time(String value) { return value.length() >= 16 ? value.substring(11,16) : value; }
    private static String compactDate(String value) { if (value.length() < 16) return value; return value.substring(8,10) + "." + value.substring(5,7) + "  " + value.substring(11,16); }
    private static String dayLabel(String value) { try { return java.time.LocalDate.parse(value.substring(0,10)).format(DateTimeFormatter.ofPattern("d MMM", RU)); } catch (Exception error) { return "Сегодня"; } }
    private static String initials(String value) { String[] names = value.trim().split("\\s+"); if (names.length == 0 || names[0].isEmpty()) return "В"; String first = names[0].substring(0,1); return (first + (names.length > 1 ? names[1].substring(0,1) : "")).toUpperCase(RU); }

    /** Wake feedback stays visible even when a result sheet is scrolled or another tab is open. */
    private final class VoiceIndicator extends SmartVoiceView {
        final TextView status;
        VoiceIndicator(boolean inSheet) {
            super(MainActivity.this);
            setId(inSheet ? R.id.voice_sheet_indicator : R.id.voice_activation_indicator);
            status = getStatusView();
            setFocusable(true); setContentDescription("Голосовой помощник");
        }
        void update(boolean active, boolean acknowledged, String message) {
            boolean blocked = visible && connected && voiceEnabled && voice.isMicrophoneBlocked();
            boolean processing = visible && connected && voiceEnabled && "Распознаю запрос…".equals(message);
            boolean checking = visible && connected && voiceEnabled && "Проверяю обращение…".equals(message);
            boolean rejected = visible && connected && voiceEnabled && "Не расслышал. Повторите запрос.".equals(message);
            acknowledged = acknowledged && !processing && !checking && !rejected;
            String subtitle = active ? (heardText.isEmpty() ? "Произнесите запрос" : "Вы говорите: «" + heardText + "»")
                    : acknowledged ? (heardText.isEmpty() ? "Обрабатываю запрос" : heardText)
                    : processing ? "Проверяю фразу и сумму" : checking ? "Можно продолжать говорить" : rejected ? "Повторите запрос" : message;
            setState(blocked ? "Микрофон недоступен" : active ? "Слушаю вас" : acknowledged ? "Запрос принят"
                    : processing ? "Распознаю запрос" : checking ? "Проверяю обращение" : rejected ? "Не расслышал" : "Эй, драйви", subtitle,
                    active ? State.LISTENING : acknowledged ? State.ACCEPTED : State.IDLE);
        }
    }

    /** Small vector icons drawn with platform Canvas; no font/icon or image dependency. */
    private final class Icon extends View {
        private final String kind; private final Paint p = new Paint(Paint.ANTI_ALIAS_FLAG);
        Icon(String kind, int color) { super(MainActivity.this); this.kind = kind; p.setColor(color); p.setStyle(Paint.Style.STROKE); p.setStrokeWidth(1.8f); p.setStrokeCap(Paint.Cap.ROUND); p.setStrokeJoin(Paint.Join.ROUND); setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO); }
        void setColor(int color) { if (p.getColor() != color) { p.setColor(color); invalidate(); } }
        @Override protected void onDraw(Canvas c) { super.onDraw(c); c.save(); c.scale(getWidth()/28f, getHeight()/28f); c.translate(2,2);
            if (kind.equals("menu") || kind.equals("orders")) { for (int i=0;i<3;i++) { float y=5+i*7; c.drawLine(kind.equals("orders")?7:2,y,22,y,p); if(kind.equals("orders"))c.drawCircle(2,y,1,p); } }
            else if (kind.equals("more")) { p.setStyle(Paint.Style.FILL); for (int i = 0; i < 3; i++) c.drawCircle(12, 5 + i * 7, 2.2f, p); }
            else if (kind.equals("assistant")) { path(c,12,1,15,8,22,11,15,14,12,21,9,14,2,11,9,8,12,1); c.drawLine(21,1,21,5,p);c.drawLine(19,3,23,3,p); }
            else if (kind.equals("microphone")) { c.drawRoundRect(8,1,16,15,4,4,p); c.drawArc(4,6,20,21,0,180,false,p); c.drawLine(12,21,12,24,p); c.drawLine(8,24,16,24,p); }
            else if (kind.equals("income") || kind.equals("wallet")) { c.drawRoundRect(2,5,22,20,2,2,p); c.drawLine(4,2,19,2,p); if(kind.equals("wallet")){c.drawRoundRect(15,10,23,16,1,1,p);c.drawCircle(18,13,.5f,p);}else{c.drawCircle(12,12.5f,4,p);c.drawLine(5,9,5,16,p);c.drawLine(19,9,19,16,p);} }
            else if (kind.equals("star")) { path(c,12,1,15,8,23,9,17,15,18,23,12,19,5,23,7,15,1,9,9,8,12,1); }
            else if (kind.equals("settings")) { c.drawCircle(12,12,4,p); for(int i=0;i<8;i++){double a=i*Math.PI/4;float x=(float)Math.cos(a),y=(float)Math.sin(a);c.drawLine(12+8*x,12+8*y,12+11*x,12+11*y,p);} c.drawCircle(12,12,8,p); }
            else if(kind.equals("refresh")){c.drawArc(3,3,21,21,45,290,false,p);path(c,16,2,21,3,22,8);}
            else if(kind.equals("pin")){c.drawArc(4,1,20,17,180,180,false,p);path(c,4,9,5,14,12,24,19,14,20,9);c.drawCircle(12,9,3,p);}
            else if(kind.equals("person")){c.drawCircle(12,6,4,p);c.drawArc(3,13,21,31,180,180,false,p);}
            else if(kind.equals("car")){path(c,2,17,2,11,5,5,18,5,22,11,22,17,2,17);c.drawLine(3,11,21,11,p);c.drawCircle(6,18,2,p);c.drawCircle(18,18,2,p);}
            else if(kind.equals("globe")){c.drawCircle(12,12,10,p);c.drawOval(7,2,17,22,p);c.drawLine(2,12,22,12,p);}
            else if(kind.equals("shield")){path(c,12,1,21,5,20,15,17,20,12,23,7,20,4,15,3,5,12,1);path(c,7,12,10,15,17,8);}
            else if(kind.equals("info")){c.drawCircle(12,12,10,p);c.drawCircle(12,7,.5f,p);c.drawLine(12,11,12,17,p);}
            else if(kind.equals("chat")){path(c,2,3,22,3,22,18,10,18,5,23,5,18,2,18,2,3);for(int i=0;i<3;i++)c.drawCircle(7+i*5,10,.6f,p);}
            else if(kind.equals("edit")){path(c,3,5,3,22,20,22,20,14);path(c,9,15,10,10,20,1,24,5,14,15,9,15);}
            else {c.drawRoundRect(5,2,20,23,3,3,p);path(c,9,12,12,15,17,9);}
            c.restore(); }
        private void path(Canvas c,float... points){Path path=new Path();path.moveTo(points[0],points[1]);for(int i=2;i<points.length;i+=2)path.lineTo(points[i],points[i+1]);c.drawPath(path,p);}
    }
}
