package ru.drive.demo.uitest;

import android.accessibilityservice.AccessibilityServiceInfo;
import android.app.Activity;
import android.app.Instrumentation;
import android.app.UiAutomation;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.Rect;
import android.os.Bundle;
import android.os.SystemClock;
import android.text.Layout;
import android.view.View;
import android.view.ViewGroup;
import android.view.accessibility.AccessibilityNodeInfo;
import android.widget.TextView;
import org.json.JSONArray;
import org.json.JSONObject;
import java.io.File;
import java.io.FileOutputStream;
import java.nio.charset.StandardCharsets;
import java.math.BigDecimal;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.net.URI;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Real APK/API UI checks; optional voiceui injects final text at the real activity dispatcher. */
public final class SmokeInstrumentation extends Instrumentation {
    private Bundle arguments;
    private UiAutomation automation;
    private Activity activity;
    private File directory;
    private final JSONArray checks = new JSONArray();
    private final JSONArray screenshots = new JSONArray();
    private long started;
    private long narrationFinishedAt;
    private int screenshotIndex;
    private LatencyGateProxy latencyProxy;
    private boolean voiceUiMode;
    private boolean recordedMode;

    @Override public void onCreate(Bundle args) { super.onCreate(args); arguments = args == null ? new Bundle() : args; start(); }
    @Override public void onStart() {
        started = SystemClock.elapsedRealtime();
        Bundle output = new Bundle();
        JSONObject report = new JSONObject();
        boolean success = false;
        try {
            String server = arguments.getString("server", "http://10.0.2.2:8000");
            String upstream = server;
            String pairing = arguments.getString("pairingcode", "");
            String driver = arguments.getString("driver", "true".equals(arguments.getString("recorded", "false")) ? "" : "23357");
            if (pairing.isEmpty()) throw new IllegalArgumentException("Supply -e pairingcode with the server pairing code");
            voiceUiMode = "true".equals(arguments.getString("voiceui", "false"));
            recordedMode = "true".equals(arguments.getString("recorded", "false"));
            if (recordedMode) {
                assertTrue(!voiceUiMode && !"true".equals(arguments.getString("latency", "false")), "recorded is a separate mode");
                requirePrivateVoiceTestServer(server, 8002);
            }
            if (voiceUiMode) {
                assertTrue(!"true".equals(arguments.getString("latency", "false")), "voiceui and latency are separate modes");
                requirePrivateVoiceTestServer(server);
                latencyProxy = new LatencyGateProxy(server, true);
                server = latencyProxy.address();
            } else if ("true".equals(arguments.getString("latency", "false"))) {
                latencyProxy = new LatencyGateProxy(server);
                server = latencyProxy.address();
            }
            directory = new File(getTargetContext().getExternalFilesDir(null), "ui-smoke");
            if (!directory.exists() && !directory.mkdirs()) throw new IllegalStateException("Cannot create screenshot directory");
            automation = getUiAutomation();
            AccessibilityServiceInfo service = automation.getServiceInfo();
            service.flags |= AccessibilityServiceInfo.FLAG_REPORT_VIEW_IDS | AccessibilityServiceInfo.FLAG_RETRIEVE_INTERACTIVE_WINDOWS | AccessibilityServiceInfo.FLAG_INCLUDE_NOT_IMPORTANT_VIEWS;
            automation.setServiceInfo(service);
            Intent launch = new Intent().setClassName("ru.drive.demo", "ru.drive.demo.MainActivity")
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TASK);
            activity = startActivitySync(launch);
            pause(800);
            if (findId("server_input") == null) {
                clickId("settings_button"); clickText("Подключение к компьютеру", true);
            }
            setText("server_input", server); setText("pairing_input", pairing); setText("driver_input", driver);
            clickId("connect_button");
            await(() -> findId("orders_tab") != null && findId("server_input") == null && !textOfId("demo_status").contains("Нет соединения")
                    && findText("Доступные заказы", false) != null, 45000, "Connection failed");
            pass("paired_real_server"); assertNoConfiguredExpenses(); screenshot("orders");
            if (recordedMode) { testRecordedUi(); success = true; return; }
            if (voiceUiMode) {
                testVoiceUi(latencyProxy, upstream, pairing, driver);
                success = true;
                return;
            }
            if (latencyProxy != null) {
                testAcceptanceLatency(latencyProxy, upstream, pairing, driver);
                success = true;
                return;
            }
            assertOrderFeed(); pass("all_orders_sorted_by_pickup_distance");
            assertNavigationCentered(); pass("orders_navigation_glyphs_centered");
            assertNotificationSwitch(); pass("notification_toggle_independent_from_trip");
            testDistrictControls();
            openFirstOrder("available_orders"); assertOrderDetails();
            pass("details_quick_bid_labels_use_passenger_price_plus_30_and_50");
            aiPriceFor(availableAIProposal()); pass("details_ai_price_is_readable");
            clickId("order_details_close");

            clickId("income_tab"); await(() -> rideCount() >= 0, 10000, "Income summary not visible");
            int originalRides = rideCount(); assertNavigationCentered(); pass("income_navigation_glyphs_centered");
            pass("income_screen"); assertNoConfiguredExpenses(); screenshot("income"); clickId("orders_tab");

            clickId("menu_button"); await(() -> findId("drawer") != null, 10000, "Driver drawer did not open");
            screenshot("driver_profile_drawer"); clickText("Стать пассажиром", true); pause(500);
            assertTrue(findId("drawer") != null, "Passenger placeholder changed navigation");
            pass("passenger_button_is_inert"); back();

            assertTrue(findId("assistant_button") == null, "Removed floating assistant button is still visible");
            clickId("voice_activation_indicator");
            assertTrue(findId("assistant_input") == null, "Old text question input is still visible");
            assertTrue(findId("voice_panel_status") != null && findId("voice_toggle") != null, "Voice controls missing");
            pass("voice_panel_opens_from_top_indicator_without_floating_button");
            clickText("Где ждать поблизости", true);
            awaitResult("Где ждать заказ"); assertTrue(findText("Район ", true) != null, "No zone recommendation");
            pass("quick_waiting_zone"); screenshot("assistant_nearby_zone");
            assertNoConfiguredExpenses(); assertResultAutoCloses(5000);
            testDismissedResultTimer();
            if ("true".equals(arguments.getString("audio", "false"))) testResultReplayAndStop();

            quick("Когда выйти и закончить", "План смены", "shift_plan");
            quick("Куда после высадки", "После высадки", "after_dropoff");
            clickId("voice_activation_indicator"); clickText("Выгодные заказы", true); awaitResult("Выгодные заказы");
            assertOfferActions(); pass("profitable_order_action_layout"); screenshot("profitable_order_actions");
            aiPriceFor(availableAIProposal()); pass("profitable_order_ai_price_is_readable");
            clickId("order_actions_custom");
            await(() -> findId("custom_price_input") != null, 10000, "Custom price entry is missing");
            setText("custom_price_input", "0"); clickId("custom_price_submit"); pause(500);
            assertTrue(findId("custom_price_input") != null, "Invalid zero price was accepted");
            screenshot("custom_price_validation"); clickText("Отмена", false); pass("custom_price_entry_rejects_zero");

            back(); clickId("voice_activation_indicator"); clickText("Какую ставку предложить", true);
            await(() -> findText("Для какого заказа?", false) != null, 10000, "Bid order selector missing");
            AccessibilityNodeInfo firstOrder = find(automation.getRootInActiveWindow(), "android:id/text1", null, false);
            assertTrue(firstOrder != null, "No available order for spoken bid function"); click(firstOrder);
            awaitResult("Рекомендуемая ставка");
            assertTrue(findText("Минимальная ставка", false) != null, "Missing bid threshold");
            assertNoConfiguredExpenses();
            if ("true".equals(arguments.getString("audio", "false"))) testAudio();
            pass("neural_bid_quote"); screenshot("assistant_bid"); back();

            clickId("voice_activation_indicator"); clickText("Выгодные заказы", true); awaitResult("Выгодные заказы");
            AccessibilityNodeInfo aiOffer = availableAIProposal();
            String acceptedAIPrice = aiPriceFor(aiOffer);
            click(aiOffer);
            await(() -> {
                assertNoActionConfirmation();
                AccessibilityNodeInfo complete = findId("active_trip_complete");
                return findId("active_trip_screen") != null && complete != null && complete.isEnabled();
            }, 45000, "Direct AI offer did not enter the confirmed full-screen trip");
            pass("ai_offer_submits_without_confirmation");
            assertActiveTrip(acceptedAIPrice); pass("accepted_trip_owns_full_activity_viewport");
            assertTrue(findId("smart_queued_order") == null, "Fresh trip unexpectedly has a reserved next order");
            back(); assertActiveTrip(acceptedAIPrice); pass("back_cannot_return_to_feed_during_trip");
            pass("accept_order_at_displayed_ai_price"); screenshot("active_trip");
            clickId("active_trip_complete");
            await(() -> {
                assertNoActionConfirmation();
                return findId("active_trip_screen") == null && findId("orders_tab") != null
                        && findId("available_orders") != null;
            }, 45000, "Direct trip completion did not return to the feed");
            pass("trip_completes_without_confirmation");
            pause(500); assertTrue(findId("assistant_result") == null, "Completion unexpectedly opened an after-dropoff recommendation");
            pass("no_automatic_after_dropoff_popup");
            clickId("income_tab"); await(() -> rideCount() == originalRides + 1, 45000, "Income ride count did not increment");
            pass("complete_trip_and_income_increment"); screenshot("income_after_completed_trip");
            clickText("Итог дня с помощником", true); awaitResult("Итог дня");
            pass("daily_report"); screenshot("assistant_daily_report"); assertNoConfiguredExpenses(); assertResultAutoCloses(8000);

            clickId("voice_activation_indicator"); clickText("Пора ли сделать перерыв", true); awaitResult("Ритм работы");
            pass("break_recommendation"); screenshot("assistant_break"); assertResultAutoCloses(5000);
            clickId("priority_tab"); assertTrue(findText("Этот раздел показан", true) != null, "Priority placeholder missing");
            clickId("payment_tab"); assertTrue(findText("Этот раздел показан", true) != null, "Payment placeholder missing");
            pass("remaining_tabs_are_placeholders"); clickId("orders_tab"); screenshot("orders_final");
            success = true;
        } catch (Throwable error) {
            try { report.put("error", error.getClass().getSimpleName() + ": " + error.getMessage()); screenshot("failure"); dumpTree(); }
            catch (Exception ignored) { }
        } finally {
            if (latencyProxy != null) {
                if (activity != null) runOnMainSync(() -> activity.finish());
                latencyProxy.close();
            }
            try {
                report.put("success", success).put("checks", checks).put("screenshots", screenshots)
                        .put("elapsed_ms", SystemClock.elapsedRealtime() - started)
                        .put("method", recordedMode ? "Recorded scenario UI/button and final-text dispatcher checks; separate interactive ledger, immutable recording; NOT ASR or hardware playback timing verification"
                                : voiceUiMode ? "Final-text dispatcher injection by reflection on main thread; real APK, UI, plan and mutation APIs; NOT ASR/microphone verification"
                                : latencyProxy == null ? "Android Instrumentation + UiAutomation, actual APK and real local model API"
                                : "Android Instrumentation + UiAutomation, real API through latch-controlled loopback proxy")
                        .put("screenshots_directory", directory == null ? JSONObject.NULL : directory.getAbsolutePath());
                if (directory != null) write(new File(directory, "result.json"), report.toString(2));
                output.putString("result_json", report.toString());
                output.putString("stream", "\n" + (success ? "PASS " : "FAIL ") + checks.length() + " UI checks. " + report.optString("error") + "\n");
            } catch (Exception error) { output.putString("stream", error.toString()); }
            finish(success ? Activity.RESULT_OK : Activity.RESULT_CANCELED, output);
        }
    }

    private void quick(String action, String title, String name) throws Exception {
        clickId("voice_activation_indicator"); clickText(action, true); awaitResult(title); pass(name); screenshot("assistant_" + name);
        assertNoConfiguredExpenses(); assertResultAutoCloses(5000);
    }

    private void requirePrivateVoiceTestServer(String server) throws Exception {
        requirePrivateVoiceTestServer(server, 8001);
    }
    private void requirePrivateVoiceTestServer(String server, int port) throws Exception {
        assertTrue("true".equals(arguments.getString("isolated", "false")), "voiceui requires -e isolated true for an expendable test database");
        URI uri = new URI(server);
        String host = uri.getHost() == null ? "" : uri.getHost();
        String[] octets = host.split("\\.");
        boolean ipv4 = octets.length == 4;
        for (String part : octets) if (!part.matches("[0-9]{1,3}") || Integer.parseInt(part) > 255) { ipv4 = false; break; }
        boolean local = host.equals("localhost") || (ipv4 && (host.equals("127.0.0.1") || host.startsWith("10.")
                || host.startsWith("192.168.") || host.matches("172\\.(?:1[6-9]|2[0-9]|3[01])\\..+")));
        assertTrue(local && uri.getPort() == port && "http".equals(uri.getScheme())
                && uri.getUserInfo() == null && uri.getQuery() == null && uri.getFragment() == null
                && (uri.getPath() == null || uri.getPath().isEmpty()),
                "This mode accepts only a private HTTP test server on port " + port);
    }

    private void testRecordedUi() throws Exception {
        JSONObject session = readDemo("/demo/session");
        assertTrue("recorded_shift".equals(session.optString("mode")), "Expected isolated recorded server");
        assertTrue(!session.optString("driver_id").isEmpty(), "Recorded server did not return canonical CSV driver");
        assertTrue(session.optString("driver_id").equals(((JSONObject)activityField("session")).optString("driver_id")),
                "Optional empty input overwrote the canonical CSV driver");
        pass("recorded_connection_accepts_empty_driver_and_uses_csv_identity");
        JSONObject state = session.optJSONObject("recorded_state");
        assertTrue(state != null && "running".equals(state.optString("status")), "Start an expendable recording from its panel before this test");
        assertTrue(textOfId("orders_sort").contains("порядок и состав из CSV"), "Recorded feed is presented as resorted city feed");
        assertTrue(findId("status_button") != null && findId("status_button").isEnabled(), "Recorded notification preference is disabled");
        boolean notificationsWereEnabled = findId("status_button").isChecked();
        if (notificationsWereEnabled) {
            clickId("status_button");
            await(() -> findId("status_button") != null && findId("status_button").isEnabled()
                    && !findId("status_button").isChecked(), 12000, "Could not disable recorded popup preference");
        }
        assertTrue(readDemo("/demo/recorded/notifications").optJSONArray("notifications") != null,
                "Disabling popups removed access to raw CSV notifications");
        pass("recorded_notifications_are_a_presentation_preference");
        clickId("voice_activation_indicator");
        boolean voiceWasEnabled = textOfId("voice_toggle").equals("Выключить микрофон");
        if (voiceWasEnabled) clickId("voice_toggle");
        back();
        clickId("district_tab");
        assertTrue(findId("district_select") == null || !findId("district_select").isEnabled(), "Recorded district can be changed");
        pass("recorded_time_and_driver_state_are_read_only");
        clickId("priority_tab");
        assertTrue(findText("Уведомления", false) != null, "Recorded notifications tab missing");
        pass("recorded_notifications_have_separate_screen"); screenshot("recorded_notifications");
        clickId("orders_tab");
        dispatchVoiceText("не принимай первый заказ");
        await(() -> !Boolean.TRUE.equals(activityField("recordedCommandPending")), 12000, "Negative command did not finish");
        assertNoServerTrip();
        String first = firstVisibleOrderId();
        JSONArray shownOrders = (JSONArray)activityField("orders");
        double passengerPrice = shownOrders.getJSONObject(0).optDouble("offered_price");
        openFirstOrder("available_orders");
        assertTrue(first.equals(activityField("detailOrderId")), "Details opened a different recorded order");
        clickId("order_actions_plus30");
        await(() -> !Boolean.TRUE.equals(activityField("recordedCommandPending")) && findId("active_trip_screen") != null,
                12000, "Recorded bid did not open the simulated trip screen");
        assertNoActionConfirmation();
        JSONObject accepted = readDemo("/demo/trip-state").optJSONObject("order");
        assertTrue(accepted != null && Math.abs(accepted.optDouble("offered_price") - passengerPrice - 30) < .01,
                "Simulated acceptance did not retain the chosen bid");
        pass("recorded_bid_simulates_acceptance_at_the_displayed_price");
        assertTrue(first.equals(readDemo("/demo/session").optString("active_order_id")), "A different order was accepted");
        assertTrue(findId("trip_skip") == null || !findId("trip_skip").isVisibleToUser(), "Recorded trip exposes clock skip");
        JSONArray localOrders = (JSONArray)activityField("orders");
        for (int i = 0; i < localOrders.length(); i++) assertTrue("open".equals(localOrders.getJSONObject(i).optString("status")), "A recorded card was pinned/accepted locally");
        back(); assertTrue(findId("active_trip_screen") != null, "Back escaped active recorded trip");
        pass("recorded_trip_overlay_locks_navigation_without_changing_csv_feed");
        dispatchVoiceText("открой доходы");
        await(() -> !Boolean.TRUE.equals(activityField("recordedCommandPending")), 12000, "Navigation command did not finish");
        assertTrue(findId("active_trip_screen") != null, "Voice navigation escaped active trip");
        if ("true".equals(arguments.getString("recordedend", "false"))) {
            testRecordedSessionEnd(); return;
        }
        dispatchVoiceText("заверши поездку");
        await(() -> !Boolean.TRUE.equals(activityField("recordedCommandPending")) && findId("active_trip_screen") == null,
                12000, "Voice did not complete the exact recorded overlay trip");
        assertNoActionConfirmation(); assertNoServerTrip();
        assertTrue(session.optString("run_id").equals(readDemo("/demo/session").optString("run_id")), "Completion reset the recorded run");
        pass("recorded_voice_completion_returns_to_live_recording");
        dispatchVoiceText("открой доходы");
        await(() -> !Boolean.TRUE.equals(activityField("recordedCommandPending")) && findText("Демонстрационные поездки", false) != null,
                12000, "Recorded income did not identify the separate demo ledger");
        assertTrue(readDemo("/demo/income").optInt("completed_rides") >= 1, "Completed overlay trip missing from demo income");
        pass("recorded_income_labels_demo_outcomes");
        dispatchVoiceText("покажи ленту заказов");
        await(() -> !Boolean.TRUE.equals(activityField("recordedCommandPending")) && findId("available_orders") != null,
                12000, "Recorded navigation did not restore feed");
        assertNoServerTrip(); screenshot("recorded_feed_after_command");
        if ("true".equals(arguments.getString("recordedadvice", "false"))) testRecordedAdvice();
        if ("true".equals(arguments.getString("recordedsmart", "false"))) testRecordedSmartReservation();
        if (notificationsWereEnabled && findId("status_button") != null && !findId("status_button").isChecked()) {
            clickId("status_button");
            await(() -> findId("status_button") != null && findId("status_button").isEnabled()
                    && findId("status_button").isChecked(), 12000, "Could not restore notification preference");
        }
        if (voiceWasEnabled) { clickId("voice_activation_indicator"); clickId("voice_toggle"); back(); }
    }

    /** Optional: requires an actual upcoming CSV notification in the expendable run; never invents an offer. */
    private void testRecordedSmartReservation() throws Exception {
        dispatchVoiceText("прими первый заказ");
        await(() -> !Boolean.TRUE.equals(activityField("recordedCommandPending")) && findId("active_trip_screen") != null,
                12000, "Could not start the primary simulated trip");
        String primary = readDemo("/demo/session").optString("active_order_id");
        dispatchVoiceText("включи уведомления");
        await(() -> !Boolean.TRUE.equals(activityField("recordedCommandPending")), 12000, "Notification preference command failed");
        await(() -> findId("smart_offer") != null, 45000, "Fixture needs an upcoming unconsumed CSV notification within 45 seconds");
        JSONObject offer = (JSONObject)activityField("smartOffer");
        JSONObject announced = offer.getJSONObject("order");
        String next = announced.optString("order_id");
        assertTrue(!primary.equals(next), "Smart notification repeats the current trip");
        JSONObject context = capturedVoiceContext();
        assertTrue("smart".equals(context.optString("screen"))
                && offer.optString("notification_id").equals(context.optString("notification_id"))
                && next.equals(context.optString("selected_order_id")), "Popup command targets another screen or notification");
        assertTrue(context.optJSONArray("orders").length() == 0, "Popup voice context exposes hidden feed ordinals");
        for (String id : new String[]{"smart_timer", "smart_voice_panel", "smart_plus30", "smart_plus50", "smart_ai_propose", "smart_custom", "smart_accept"})
            assertTrue(findId(id) != null, "Recorded smart popup lacks " + id);
        boolean bid = "bid".equals(arguments.getString("recordedsmartaction", "accept"));
        double expectedPrice = announced.optDouble("offered_price") + (bid ? 30 : 0);
        clickId(bid ? "smart_plus30" : "smart_accept");
        await(() -> !Boolean.TRUE.equals(activityField("recordedCommandPending")) && findId("smart_queued_order") != null,
                12000, "Accepted smart order was not pinned above the trip");
        assertNoActionConfirmation();
        JSONObject trip = readDemo("/demo/trip-state");
        JSONObject queued = trip.optJSONObject("queued_order");
        assertTrue(queued != null && next.equals(queued.optString("order_id"))
                && Math.abs(queued.optDouble("offered_price") - expectedPrice) < .01, "Queued order or accepted price differs from the popup");
        // A delayed poll carrying the previous valid offer cannot reopen a popup after reservation.
        Method showSmart = activity.getClass().getDeclaredMethod("showSmartOffer", JSONObject.class); showSmart.setAccessible(true);
        final Throwable[] staleFailure = {null};
        runOnMainSync(() -> { try { showSmart.invoke(activity, offer); } catch (Throwable failure) { staleFailure[0] = failure; } });
        assertTrue(staleFailure[0] == null && activityField("smartDialog") == null,
                "A stale offer reopened after the next trip had been accepted");
        clickId("smart_queued_order");
        assertTrue(next.equals(activityField("detailOrderId")) && Boolean.TRUE.equals(activityField("detailQueued")),
                "Next-order details opened another order");
        assertTrue(findId("order_actions_accept") == null, "Queued details allow accepting the same order twice");
        screenshot("recorded_smart_reserved_details");
        // Only the modal closes at eight seconds; the reservation and full trip remain.
        await(() -> activityField("orderDetailsDialog") == null, 10000, "Next-order details did not close after eight seconds");
        assertTrue(findId("active_trip_screen") != null && findId("smart_queued_order") != null,
                "Closing queued details discarded the trip or next-order button");
        // Keep notifications enabled while crossing the source TTL; a reserved next trip suppresses popups.
        long quietUntil = SystemClock.elapsedRealtime() + 23000;
        while (SystemClock.elapsedRealtime() < quietUntil) {
            assertTrue(activityField("smartDialog") == null, "Another smart popup interrupted a trip with an existing reservation");
            SystemClock.sleep(500);
        }
        clickId("smart_queued_order");
        assertTrue(next.equals(activityField("detailOrderId")) && Boolean.TRUE.equals(activityField("detailQueued")),
                "CSV notification expiry prevented reopening the accepted next-order details");
        assertTrue(next.equals(readDemo("/demo/session").optString("queued_order_id")), "CSV expiry erased the reservation");
        back();
        dispatchVoiceText("выключи уведомления");
        await(() -> !Boolean.TRUE.equals(activityField("recordedCommandPending")), 12000, "Could not pause popup presentation before fixture cleanup");
        dispatchVoiceText("заверши поездку");
        await(() -> !Boolean.TRUE.equals(activityField("recordedCommandPending")), 12000, "Primary trip completion failed");
        assertTrue(findId("active_trip_screen") != null && next.equals(readDemo("/demo/session").optString("active_order_id")),
                "Reserved order did not become the full-screen current trip");
        back(); assertTrue(findId("active_trip_screen") != null, "Promotion unlocked navigation to the feed");
        dispatchVoiceText("заверши поездку");
        await(() -> !Boolean.TRUE.equals(activityField("recordedCommandPending")) && findId("active_trip_screen") == null,
                12000, "Promoted trip did not finish");
        assertNoServerTrip();
        pass("recorded_smart_" + (bid ? "bid" : "accept") + "_reservation_survives_csv_expiry_and_promotes");
    }

    /** Optional near-end fixture: wait for the real server deadline, without altering recorded time. */
    private void testRecordedSessionEnd() throws Exception {
        Object client = activityField("api");
        await(() -> findId("active_trip_screen") == null && findText("Сессия симуляции завершена", false) != null,
                60000, "Fixture must reach its natural recorded deadline within 60 seconds");
        assertTrue(client == activityField("api") && Boolean.TRUE.equals(activityField("connected")), "Session end discarded the reusable connection");
        assertTrue(activityField("recordedActiveOrder") == null && activityField("queuedOrder") == null,
                "Finished recording kept the trip overlay locked");
        for (String field : new String[]{"smartDialog", "orderDetailsDialog", "currentSheet", "voiceUiContext"})
            assertTrue(activityField(field) == null, "Finished recording retained " + field);
        assertTrue(Integer.valueOf(0).equals(activityField("tab")), "Session end did not return to the feed");
        assertTrue(((JSONArray)activityField("orders")).length() == 0, "Finished feed still presents actionable old orders");
        Object voice = activityField("voice");
        Method running = voice.getClass().getDeclaredMethod("isRunning"); running.setAccessible(true);
        assertTrue(!Boolean.TRUE.equals(running.invoke(voice)), "Voice channel survived session expiry");
        SystemClock.sleep(3000); // Several ordinary poll responses must not restore the accepted ledger trip.
        assertTrue(activityField("recordedActiveOrder") == null && findId("active_trip_screen") == null,
                "Late trip snapshot resurrected the expired screen");
        dispatchVoiceText("прими первый заказ");
        assertTrue(activityField("recordedActiveOrder") == null && !Boolean.TRUE.equals(activityField("recordedCommandPending")),
                "A late user command reopened a finished recording");
        pass("recorded_natural_expiry_closes_overlays_voice_and_keeps_connection");
        screenshot("recorded_session_finished");
    }

    /** Invokes the real seven-button dispatcher; answers still come from the isolated server. */
    private void testRecordedAdvice() throws Exception {
        String[] actions = {"waiting_zone", "shift_plan", "orders", "bid", "after_dropoff", "break", "daily_report"};
        String[] titles = {"Где ждать заказ", "План смены", "Выгодные заказы", "Рекомендуемая ставка", "После высадки", "Ритм работы", "Итог дня"};
        for (int i = 0; i < actions.length; i++) {
            final String action = actions[i], title = titles[i];
            final Throwable[] error = new Throwable[1];
            runOnMainSync(() -> {
                try {
                    Method ask = activity.getClass().getDeclaredMethod("ask", String.class, String.class, JSONObject.class);
                    ask.setAccessible(true);
                    Field field = activity.getClass().getDeclaredField("orders"); field.setAccessible(true);
                    JSONArray visible = (JSONArray)field.get(activity);
                    ask.invoke(activity, action, title, visible.length() == 0 ? null : visible.optJSONObject(0));
                } catch (Throwable failure) { error[0] = failure; }
            });
            if (error[0] != null) throw new IllegalStateException("Recorded advice dispatcher failed", error[0]);
            await(() -> !Boolean.TRUE.equals(activityField("recordedCommandPending"))
                    && findId("assistant_result") != null && findText(title, false) != null, 30000,
                    "Recorded answer screen missing for " + action);
            assertTrue(findId("audio_play") == null, "Recorded answer exposes duplicate legacy /me/speech playback");
            if ("orders".equals(action)) {
                JSONObject context = capturedVoiceContext();
                JSONArray shown = (JSONArray)activityField("sheetVoiceOrders");
                assertTrue(!context.optString("advice_view_id").isEmpty(), "Server-issued profitable-order view token was not captured");
                assertTrue(context.optString("advice_view_id").equals(activityField("sheetVoiceAdviceViewId")), "Captured view token differs from displayed advice");
                JSONArray refs = context.optJSONArray("orders");
                assertTrue(shown != null && shown.length() <= 5 && refs != null && refs.length() == shown.length(), "Voice ordinal list differs from the five displayed cards");
                for (int n = 0; n < shown.length(); n++) assertTrue(
                        shown.optJSONObject(n).optString("order_id").equals(refs.optJSONObject(n).optString("order_id")),
                        "Voice ordinal silently reorders the profitable cards");
            }
            assertNoConfiguredExpenses(); screenshot("recorded_advice_" + action);
            back();
            assertTrue(capturedVoiceContext().optString("advice_view_id").isEmpty(), "Closed advice view leaked its token into the feed");
            pass("recorded_assistant_screen_" + action);
        }
    }

    private JSONObject capturedVoiceContext() {
        final JSONObject[] result = new JSONObject[1]; final Throwable[] error = new Throwable[1];
        runOnMainSync(() -> {
            try {
                Method capture = activity.getClass().getDeclaredMethod("captureVoiceUiContext"); capture.setAccessible(true);
                Object value = capture.invoke(activity);
                Field context = value.getClass().getDeclaredField("context"); context.setAccessible(true);
                result[0] = (JSONObject)context.get(value);
            } catch (Throwable failure) { error[0] = failure; }
        });
        if (error[0] != null) throw new IllegalStateException("Could not observe captured voice context", error[0]);
        return result[0];
    }

    /** Read actual application state for assertions; never write private fields or fabricate a plan. */
    private Object activityField(String name) {
        final Object[] value = new Object[1]; final Throwable[] error = new Throwable[1];
        runOnMainSync(() -> {
            try { Field field = activity.getClass().getDeclaredField(name); field.setAccessible(true); value[0] = field.get(activity); }
            catch (Throwable failure) { error[0] = failure; }
        });
        if (error[0] != null) throw new IllegalStateException("Cannot observe activity field " + name, error[0]);
        return value[0];
    }

    private JSONObject readDemo(String path) throws Exception {
        Object client = activityField("api");
        assertTrue(client != null, "App has no paired API client");
        Method get = client.getClass().getDeclaredMethod("get", String.class); get.setAccessible(true);
        // Instrumentation thread only: actual authenticated read, never block the UI thread.
        return (JSONObject) get.invoke(client, path);
    }

    private void dispatchVoiceText(String text) throws Exception {
        final Throwable[] error = new Throwable[1];
        runOnMainSync(() -> {
            try {
                Method dispatch = activity.getClass().getDeclaredMethod("executeVoiceUiCommand", String.class);
                dispatch.setAccessible(true); dispatch.invoke(activity, text);
            } catch (Throwable failure) { error[0] = failure; }
        });
        if (error[0] != null) throw new IllegalStateException("Could not dispatch final voice text", error[0]);
    }

    private void awaitVoiceSettled() throws Exception {
        await(() -> {
            assertNoActionConfirmation();
            return !Boolean.TRUE.equals(activityField("voiceUiPending")) && !Boolean.TRUE.equals(activityField("audioPending"))
                    && activityField("player") == null && !Boolean.TRUE.equals(activityField("orderSubmitting"));
        }, 45000, "Voice action or its real TTS did not settle");
    }

    private void voiceCommand(String text) throws Exception {
        int before = latencyProxy.voicePlanDelivered.get();
        dispatchVoiceText(text);
        await(() -> {
            assertNoActionConfirmation();
            assertTrue(latencyProxy.failure == null, "Voice proxy failed: " + latencyProxy.failure);
            return latencyProxy.voicePlanDelivered.get() > before;
        }, 10000, "No real voice-command response for: " + text);
        awaitVoiceSettled();
        assertTrue(latencyProxy.voicePlanDelivered.get() == before + 1, "One final text caused duplicate plan requests");
    }

    private String firstVisibleOrderId() {
        final String[] id = new String[1];
        runOnMainSync(() -> {
            ViewGroup group = (ViewGroup) activity.findViewById(resource("available_orders"));
            assertTrue(group != null && group.getChildCount() > 0, "Paused CSV test period needs an available order");
            CharSequence description = group.getChildAt(0).getContentDescription();
            Matcher match = Pattern.compile("^Заказ ([A-Za-z0-9_.:-]+)\\. Нажмите").matcher(description == null ? "" : description.toString());
            assertTrue(match.find(), "First rendered order lacks its exact accessible ID"); id[0] = match.group(1);
        });
        return id[0];
    }

    private void assertNoServerTrip() throws Exception {
        JSONObject state = readDemo("/demo/session");
        assertTrue(state.isNull("active_order_id") || state.optString("active_order_id").isEmpty(), "Rejected command created a server trip");
        assertTrue(state.isNull("queued_order_id") || state.optString("queued_order_id").isEmpty(), "Voice fixture must not have a queued smart order");
        assertTrue(findId("active_trip_screen") == null, "Rejected command created a local trip");
    }

    private void testVoiceUi(LatencyGateProxy proxy, String upstream, String pairing, String driver) throws Exception {
        JSONObject simulation = readDemo("/demo/simulation");
        assertTrue(simulation.has("running") && !simulation.optBoolean("running", true) && !simulation.optBoolean("period_finished"),
                "voiceui needs a paused, unfinished, independently prepared CSV test day");
        assertNoServerTrip();
        AccessibilityNodeInfo notification = findId("status_button");
        assertTrue(notification != null && notification.isCheckable(), "Voice fixture needs the available-order feed");
        boolean notificationsWereEnabled = notification.isChecked();
        if (notificationsWereEnabled) {
            clickId("status_button");
            await(() -> findId("status_button") != null && findId("status_button").isEnabled()
                    && !findId("status_button").isChecked(), 10000, "Could not disable smart interruptions for the voice UI fixture");
        }
        // Disable actual capture through its ordinary UI, preventing room speech from joining text injection.
        clickId("voice_activation_indicator");
        boolean voiceWasEnabled = textOfId("voice_toggle").equals("Выключить микрофон");
        if (voiceWasEnabled) clickId("voice_toggle");
        back(); pass("voiceui_private_paused_server_and_microphone_isolated");

        voiceCommand("открой доходы");
        await(() -> rideCount() >= 0, 10000, "Voice navigation did not open income");
        int initialRides = rideCount(); pass("voiceui_navigate_income");
        voiceCommand("покажи ленту заказов");
        await(() -> findId("available_orders") != null, 10000, "Voice navigation did not return to orders");
        String first = firstVisibleOrderId();
        voiceCommand("открой первый заказ");
        await(() -> findId("order_details") != null, 10000, "Voice did not open order details");
        assertTrue(first.equals(activityField("detailOrderId")), "Voice opened a different order than the first rendered card");
        assertOrderDetails(); pass("voiceui_first_order_resolves_exact_rendered_id");
        voiceCommand("в каком мы районе");
        assertTrue(findId("order_details") != null && first.equals(activityField("detailOrderId")), "Current-zone question closed or changed details");
        assertTrue("current_zone".equals(proxy.lastVoicePlanResponse.optString("action")), "Current-zone question routed incorrectly");
        pass("voiceui_current_zone_keeps_details_open");
        int noMutations = proxy.acceptedRequests.get();
        voiceCommand("не принимай первый заказ");
        assertTrue("clarify".equals(proxy.lastVoicePlanResponse.optString("status")), "Negative command was not rejected");
        assertTrue(proxy.acceptedRequests.get() == noMutations, "Negative command submitted acceptance");
        assertNoServerTrip(); pass("voiceui_negative_accept_never_mutates");
        voiceCommand("закрой карточку заказа");
        await(() -> findId("order_details") == null && findId("available_orders") != null, 10000, "Voice did not close details");

        // Hold an actual read-only plan, navigate using the real UI, then deliver that stale plan.
        String staleFirst = firstVisibleOrderId();
        proxy.arm(); dispatchVoiceText("прими первый заказ");
        try {
            await(() -> proxy.voicePlanHeld() || proxy.failure != null, 5000, "Could not hold the real acceptance plan");
            assertTrue(proxy.failure == null, "Voice proxy failed: " + proxy.failure);
            assertTrue(proxy.lastVoicePlanResponse != null && "matched".equals(proxy.lastVoicePlanResponse.optString("status"))
                    && staleFirst.equals(proxy.lastVoicePlanResponse.optString("order_id")), "Stale-plan test did not obtain a real matching plan");
            clickId("income_tab");
        } finally { proxy.releaseVoicePlan(); }
        awaitVoiceSettled();
        assertTrue(proxy.acceptedRequests.get() == noMutations, "A plan from the old feed accepted an order after navigation");
        assertNoServerTrip(); pass("voiceui_delayed_plan_rejected_after_real_navigation");
        voiceCommand("открой заказы");
        await(() -> findId("available_orders") != null, 10000, "Feed missing after stale-plan test");

        for (int trip = 0; trip < 2; trip++) {
            String expectedId = firstVisibleOrderId();
            voiceCommand("открой первый заказ");
            assertTrue(expectedId.equals(activityField("detailOrderId")), "Displayed quote belongs to another order");
            BigDecimal price = displayedPrice(textOfId("order_actions_accept"));
            if (trip == 1) price = price.add(new BigDecimal("30"));
            String priceText = price.stripTrailingZeros().toPlainString();
            voiceCommand("закрой карточку заказа");
            assertTrue(expectedId.equals(firstVisibleOrderId()), "Paused feed changed before acceptance; select a stable isolated run");
            int beforeAccepts = proxy.acceptedRequests.get(), beforeCompletes = proxy.completedRequests.get();
            voiceCommand(trip == 0 ? "прими первый заказ" : "предложи первому заказу " + priceText + " рублей");
            await(() -> { assertNoActionConfirmation(); return tripActionsReady(); }, 15000, "Voice acceptance did not open the ready full-screen trip");
            assertTrue(proxy.acceptedRequests.get() == beforeAccepts + 1 && expectedId.equals(proxy.lastAcceptedOrderId), "Voice acceptance targeted another order or submitted twice");
            assertTrue(expectedId.equals(readDemo("/demo/session").optString("active_order_id")), "Server active trip differs from the spoken target");
            assertActiveTrip(priceText); pass(trip == 0 ? "voiceui_accept_exact_order_without_confirmation" : "voiceui_bid_exact_price_without_confirmation");
            screenshot(trip == 0 ? "voiceui_accepted_trip" : "voiceui_bid_trip");
            voiceCommand("заверши текущую поездку");
            await(() -> { assertNoActionConfirmation(); return findId("active_trip_screen") == null && findId("available_orders") != null; }, 15000,
                    "Voice completion did not return to feed");
            assertTrue(proxy.completedRequests.get() == beforeCompletes + 1 && expectedId.equals(proxy.lastCompletedOrderId), "Voice completed another trip or submitted twice");
            assertNoServerTrip(); pass("voiceui_complete_same_trip_without_confirmation_" + (trip + 1));
        }
        voiceCommand("открой доходы");
        await(() -> rideCount() == initialRides + 2, 15000, "Two voice trips did not increment income exactly twice");
        pass("voiceui_two_real_trips_reflected_in_income");
        voiceCommand("открой заказы");
        if (notificationsWereEnabled) {
            clickId("status_button");
            await(() -> findId("status_button") != null && findId("status_button").isEnabled()
                    && findId("status_button").isChecked(), 10000, "Could not restore notification preference");
        }
        if (voiceWasEnabled) { clickId("voice_activation_indicator"); clickId("voice_toggle"); back(); }
        clickId("settings_button"); clickText("Подключение к компьютеру", true);
        setText("server_input", upstream); setText("pairing_input", pairing); setText("driver_input", driver); clickId("connect_button");
        await(() -> findId("server_input") == null && findId("orders_tab") != null, 10000, "Could not restore the direct private test-server URL");
        pass("voiceui_restored_notification_microphone_preferences_and_direct_test_connection");
    }

    private void assertResultAutoCloses(long expectedMillis) throws Exception {
        awaitNarrationEnd();
        long beforeDeadline = narrationFinishedAt + expectedMillis - 1000;
        while (SystemClock.elapsedRealtime() < beforeDeadline) {
            assertTrue(findId("assistant_result") != null, "Recommendation closed before its post-narration interval");
            pause(100);
        }
        await(() -> findId("assistant_result") == null, 3000, "Recommendation did not close automatically");
        long elapsed = SystemClock.elapsedRealtime() - narrationFinishedAt;
        assertTrue(elapsed >= expectedMillis - 1000 && elapsed <= expectedMillis + 2000,
                "Unexpected post-narration result interval: " + elapsed);
        pass("result_autoclose_" + expectedMillis + "ms_after_audio_settled");
    }

    /** Observe public playback controls; no private fields, synthetic callbacks or clock changes. */
    private void awaitNarrationEnd() throws Exception {
        if (narrationFinishedAt != 0) return;
        for (int i = 0; findId("audio_play") == null && i < 10; i++) { scrollForward(); pause(100); }
        long until = SystemClock.elapsedRealtime() + 45000;
        while (SystemClock.elapsedRealtime() < until) {
            assertTrue(findId("assistant_result") != null, "Recommendation closed while audio was loading or playing");
            AccessibilityNodeInfo audio = findId("audio_play");
            assertTrue(audio != null, "Result playback control is not visible");
            String label = audio.getText() == null ? "" : audio.getText().toString();
            if (audio.isEnabled() && (label.equals("▶  Прослушать ответ") || label.equals("▶  Повторить озвучивание"))) {
                narrationFinishedAt = SystemClock.elapsedRealtime();
                checks.put(new JSONObject().put("name", "result_audio_settled").put("status", "observed")
                        .put("button_text", label).put("elapsed_ms", narrationFinishedAt - started));
                return;
            }
            pause(50);
        }
        throw new IllegalStateException("Result audio did not finish or report an error within 45 seconds");
    }

    private void testDismissedResultTimer() throws Exception {
        clickId("voice_activation_indicator"); clickText("Где ждать поблизости", true); awaitResult("Где ждать заказ");
        awaitNarrationEnd(); long originalAudioEnd = narrationFinishedAt;
        back(); clickId("voice_activation_indicator");
        while (SystemClock.elapsedRealtime() < originalAudioEnd + 5500) {
            assertTrue(findId("voice_panel_status") != null, "Old result timer closed a replacement assistant window");
            pause(100);
        }
        pass("dismissed_result_timer_cannot_close_replacement_window"); back();
    }

    private void testResultReplayAndStop() throws Exception {
        clickId("voice_activation_indicator"); clickText("Где ждать поблизости", true); awaitResult("Где ждать заказ");
        awaitNarrationEnd();
        assertTrue(textOfId("audio_play").equals("▶  Прослушать ответ"), "Optional audio test requires working server TTS");
        long replayAt = narrationFinishedAt + 3000;
        while (SystemClock.elapsedRealtime() < replayAt) {
            assertTrue(findId("assistant_result") != null, "Result closed before replay could start"); pause(50);
        }
        narrationFinishedAt = 0;
        click(findId("audio_play"));
        long until = SystemClock.elapsedRealtime() + 45000;
        boolean playing = false;
        while (SystemClock.elapsedRealtime() < until) {
            assertTrue(findId("assistant_result") != null, "Previous timer closed the result during replay");
            if (textOfId("audio_play").equals("■  Остановить")) { playing = true; break; }
            assertTrue(!textOfId("audio_play").equals("▶  Повторить озвучивание"), "Replay TTS failed");
            pause(50);
        }
        assertTrue(playing, "Replay did not enter its visible playing state");
        click(findId("audio_play"));
        awaitNarrationEnd();
        assertResultAutoCloses(5000);
        pass("replay_cancels_old_timer_and_manual_stop_starts_a_new_interval");
    }

    private void assertNoConfiguredExpenses() {
        assertNoConfiguredExpenses(automation.getRootInActiveWindow());
    }
    private void assertNoConfiguredExpenses(AccessibilityNodeInfo node) {
        if (node == null) return;
        String text = node.getText() == null ? "" : node.getText().toString().toLowerCase(java.util.Locale.ROOT);
        assertTrue(!text.contains("расход") && !text.contains("комисси"), "Obsolete configured expense text is visible: " + text);
        for (int i = 0; i < node.getChildCount(); i++) assertNoConfiguredExpenses(node.getChild(i));
    }

    /** This mode needs only one real available order, and performs no model/assistant requests. */
    private void testAcceptanceLatency(LatencyGateProxy proxy, String upstream, String pairing, String driver) throws Exception {
        AccessibilityNodeInfo notification = findId("status_button");
        assertTrue(notification != null && notification.isCheckable(), "Latency fixture needs the available-order feed");
        boolean notificationsWereEnabled = notification.isChecked();
        if (!notificationsWereEnabled) {
            clickId("status_button");
            await(() -> findId("status_button") != null && findId("status_button").isEnabled()
                    && findId("status_button").isChecked(), 8000, "Could not enable notification polling for latency fixture");
        }
        clickId("voice_activation_indicator");
        boolean voiceWasEnabled = textOfId("voice_toggle").equals("Выключить микрофон");
        if (voiceWasEnabled) clickId("voice_toggle");
        back();

        proxy.arm(); clickId("refresh_button");
        await(() -> proxy.backgroundHeld() || proxy.failure != null, 9000,
                "Fixture did not hold income + smart-offer + notifications; pause the real CSV run with an available order");
        assertTrue(proxy.failure == null, "Latency proxy failed: " + proxy.failure);
        assertTrue(proxy.backgroundHeld(), "Three background workers were not occupied");
        pass("three_background_http_workers_held_before_acceptance");
        openFirstOrder("available_orders");
        AccessibilityNodeInfo accept = findId("order_actions_accept");
        assertTrue(accept != null && accept.isEnabled(), "Real test order cannot be accepted");
        String price = textOfId("order_actions_accept");
        click(accept);
        await(() -> proxy.acceptDeliveredNanos != 0 || proxy.failure != null, 3000,
                "Accept request waited behind occupied background workers");
        assertTrue(proxy.failure == null, "Latency proxy failed: " + proxy.failure);
        JSONObject snapshot = proxy.acceptedResponse == null ? null : proxy.acceptedResponse.optJSONObject("trip_snapshot");
        assertTrue(snapshot != null && snapshot.optJSONObject("order") != null,
                "Test server must supply a real accepted trip_snapshot");
        await(this::tripActionsReady, 3000, "Accepted snapshot did not enable trip controls while background responses remained blocked");
        long responseToReadyMs = (System.nanoTime() - proxy.acceptDeliveredNanos) / 1000000;
        assertTrue(responseToReadyMs <= 3000, "Accepted response took " + responseToReadyMs + " ms to enable trip controls");
        assertTrue(proxy.backgroundHeld() && proxy.acceptedRequests.get() == 1,
                "Acceptance succeeded only after releasing background traffic, or submitted twice");
        assertActiveTrip(price);
        checks.put(new JSONObject().put("name", "accept_snapshot_enables_trip_before_background_release")
                .put("status", "passed").put("response_to_ready_ms", responseToReadyMs));
        screenshot("trip_ready_with_income_and_polls_held");

        // The held full poll contains the real pre-accept session + open card. Keep fresh
        // trip-state responses blocked, so they cannot conceal a stale-response rollback.
        proxy.releaseBackground();
        await(() -> proxy.staleResponsesDelivered() || proxy.failure != null, 2000, "Stale background responses were not delivered");
        await(() -> proxy.tripHeld() || proxy.failure != null, 2500, "Stale full poll was not reconciled through the independent trip-state request");
        assertTrue(proxy.failure == null, "Latency proxy failed: " + proxy.failure);
        long observeUntil = SystemClock.elapsedRealtime() + 600;
        do {
            assertTrue(tripActionsReady(), "Stale full poll rolled the accepted trip back to pending/feed");
            pause(30);
        } while (SystemClock.elapsedRealtime() < observeUntil);
        assertActiveTrip(price); pass("stale_full_poll_cannot_undo_accepted_snapshot");
        screenshot("trip_preserved_after_stale_full_poll");

        // Complete the real test trip and restore the direct server URL before closing the proxy.
        proxy.releaseAll(); clickId("active_trip_complete");
        await(() -> findId("active_trip_screen") == null && findId("orders_tab") != null, 8000,
                "Latency fixture cleanup could not complete its test trip");
        if (!notificationsWereEnabled) {
            clickId("status_button");
            await(() -> findId("status_button") != null && findId("status_button").isEnabled()
                    && !findId("status_button").isChecked(), 8000, "Could not restore notification preference");
        }
        if (voiceWasEnabled) { clickId("voice_activation_indicator"); clickId("voice_toggle"); back(); }
        clickId("settings_button"); clickText("Подключение к компьютеру", true);
        setText("server_input", upstream); setText("pairing_input", pairing); setText("driver_input", driver);
        clickId("connect_button");
        await(() -> findId("server_input") == null && findId("orders_tab") != null, 8000,
                "Could not restore the direct test-server connection");
        pass("latency_fixture_completed_trip_and_restored_direct_connection");
    }

    private boolean tripActionsReady() {
        final boolean[] ready = new boolean[1];
        runOnMainSync(() -> {
            View trip = activity.findViewById(resource("active_trip_screen"));
            View complete = activity.findViewById(resource("active_trip_complete"));
            View skip = activity.findViewById(resource("trip_skip"));
            ready[0] = trip != null && trip.isShown() && trip.isLaidOut() && complete != null
                    && complete.isEnabled() && (skip == null || !skip.isShown() || skip.isEnabled())
                    && activity.findViewById(resource("orders_tab")) == null;
        });
        return ready[0];
    }
    private void assertOrderFeed() throws Exception {
        final Throwable[] failure = new Throwable[1];
        runOnMainSync(() -> {
            try {
                ViewGroup active = (ViewGroup) activity.findViewById(resource("active_orders"));
                ViewGroup available = (ViewGroup) activity.findViewById(resource("available_orders"));
                TextView count = (TextView) activity.findViewById(resource("orders_count"));
                TextView sort = (TextView) activity.findViewById(resource("orders_sort"));
                assertTrue(available != null && count != null && sort != null, "Feed sections missing");
                assertTrue(active == null || active.getChildCount() == 0, "An accepted trip is still pinned in the feed");
                assertTrue(Integer.parseInt(count.getText().toString()) == available.getChildCount(), "Available count differs from rendered cards");
                assertTrue(sort.getText().toString().contains("По расстоянию до точки А"), "Distance sort explanation missing");
                double previous = -1;
                boolean unknownSeen = false;
                for (int i = 0; i < available.getChildCount(); i++) {
                    View card = available.getChildAt(i);
                    TextView pickup = (TextView) card.findViewById(resource("order_pickup"));
                    assertTrue(pickup != null, "Pickup distance missing");
                    String distance = pickup.getText().toString();
                    if (distance.equals("Расстояние до подачи неизвестно") || distance.equals("— км")) unknownSeen = true;
                    else {
                        assertTrue(!unknownSeen, "Known pickup distance appears after an unknown one");
                        Matcher km = Pattern.compile("[0-9]+(?:[,.][0-9]+)?").matcher(distance);
                        assertTrue(km.find(), "Pickup distance is not readable: " + distance);
                        double current = Double.parseDouble(km.group().replace(',', '.'));
                        assertTrue(Double.isFinite(current) && current >= previous, "Pickup distances not ordered nearest first");
                        previous = current;
                    }
                    assertTrue(card.isClickable(), "Order card must open details when tapped");
                    for (String id : new String[]{"order_actions_accept", "order_actions_custom", "order_actions_ai_propose", "order_actions_plus30", "order_actions_plus50", "trip_skip", "order_details_complete"}) {
                        View action = card.findViewById(resource(id));
                        assertTrue(action == null, "Feed card still contains an action: " + id);
                    }
                }
            } catch (Throwable error) { failure[0] = error; }
        });
        if (failure[0] != null) throw new IllegalStateException(failure[0].getMessage(), failure[0]);
    }
    private void assertActiveTrip(String acceptedPrice) throws Exception {
        for (String id : new String[]{"active_trip_screen", "active_trip_map", "active_trip_summary", "active_trip_complete", "trip_skip"})
            assertTrue(findId(id) != null, "Active trip control missing: " + id);
        assertTrue(displayedPrice(textOfId("active_trip_price")).compareTo(displayedPrice(acceptedPrice)) == 0,
                "Active trip did not retain the accepted AI price");
        AccessibilityNodeInfo map = findId("active_trip_map");
        assertTrue(map.getContentDescription() != null, "Active trip city map has no accessible description");
        for (String id : new String[]{"orders_tab", "income_tab", "priority_tab", "payment_tab", "district_tab",
                "orders_list", "available_orders", "active_orders", "menu_button", "status_button", "district_select",
                "order_details", "order_actions_accept", "order_actions_ai_propose", "order_actions_custom"})
            assertTrue(findId(id) == null, "Feed navigation or open-order controls leaked into active trip: " + id);
        final Throwable[] failure = new Throwable[1];
        runOnMainSync(() -> {
            try {
                View trip = activity.findViewById(resource("active_trip_screen"));
                assertTrue(trip != null && trip.getParent() instanceof ViewGroup,
                        "Trip must belong to the activity, not a popup window");
                ViewGroup viewport = (ViewGroup) trip.getParent();
                Rect tripBounds = new Rect(), viewportBounds = new Rect();
                assertTrue(trip.getGlobalVisibleRect(tripBounds) && viewport.getGlobalVisibleRect(viewportBounds),
                        "Trip viewport is not visible");
                // The activity root pads its content by the system status/navigation insets.
                viewportBounds.left += viewport.getPaddingLeft();
                viewportBounds.top += viewport.getPaddingTop();
                viewportBounds.right -= viewport.getPaddingRight();
                viewportBounds.bottom -= viewport.getPaddingBottom();
                int tolerance = Math.max(1, Math.round(activity.getResources().getDisplayMetrics().density));
                assertTrue(Math.abs(tripBounds.left - viewportBounds.left) <= tolerance
                                && Math.abs(tripBounds.top - viewportBounds.top) <= tolerance
                                && Math.abs(tripBounds.right - viewportBounds.right) <= tolerance
                                && Math.abs(tripBounds.bottom - viewportBounds.bottom) <= tolerance,
                        "Active trip must fill the activity viewport: " + tripBounds + " / " + viewportBounds);
            } catch (Throwable error) { failure[0] = error; }
        });
        if (failure[0] != null) throw new IllegalStateException(failure[0].getMessage(), failure[0]);
    }
    private int resource(String name) { return activity.getResources().getIdentifier(name, "id", "ru.drive.demo"); }
    private void openFirstOrder(String containerId) throws Exception {
        runOnMainSync(() -> {
            ViewGroup group = (ViewGroup)activity.findViewById(resource(containerId));
            assertTrue(group != null && group.getChildCount() > 0, "No order in " + containerId);
            group.getChildAt(0).performClick();
        });
        await(() -> findId("order_details") != null, 10000, "Order details did not open");
    }
    private void assertOrderDetails() throws Exception {
        AccessibilityNodeInfo map = findId("order_details_map");
        assertTrue(map != null && map.getContentDescription() != null, "Accessible city map missing from order details");
        AccessibilityNodeInfo accept = findId("order_actions_accept"), ai = findId("order_actions_ai_propose"), custom = findId("order_actions_custom");
        AccessibilityNodeInfo plus30 = findId("order_actions_plus30"), plus50 = findId("order_actions_plus50"), close = findId("order_details_close");
        assertTrue(accept != null && ai != null && custom != null && plus30 != null && plus50 != null && close != null, "Pinned order actions missing");
        Rect a = new Rect(), b = new Rect(), c = new Rect(), d = new Rect(), e = new Rect(), f = new Rect();
        accept.getBoundsInScreen(a); ai.getBoundsInScreen(b); custom.getBoundsInScreen(c);
        plus30.getBoundsInScreen(d); plus50.getBoundsInScreen(e); close.getBoundsInScreen(f);
        assertTrue(d.right <= e.left && e.right <= b.left && b.right <= c.left,
                "Price row must be +30, +50, AI, custom from left to right");
        assertTrue(d.top == e.top && e.top == b.top && b.top == c.top && d.bottom == e.bottom && e.bottom == b.bottom && b.bottom == c.bottom,
                "All four proposal controls must share one row");
        assertTrue(c.bottom <= a.top && a.bottom <= f.top, "Proposal row must precede Accept and Close");
        assertTrue(a.left == f.left && a.right == f.right && a.left == d.left && a.right == c.right,
                "Accept and Close must span the whole proposal row");
        BigDecimal passengerPrice = displayedPrice(accept.getText().toString());
        assertTrue(displayedPrice(plus30.getText().toString()).compareTo(passengerPrice.add(new BigDecimal("30"))) == 0, "First bid is not passenger price + 30");
        assertTrue(displayedPrice(plus50.getText().toString()).compareTo(passengerPrice.add(new BigDecimal("50"))) == 0, "Second bid is not passenger price + 50");
        assertTrue(ai.getContentDescription() != null && ai.getContentDescription().toString().contains("AI"), "AI proposal is not identifiable for accessibility");
        AccessibilityNodeInfo summary = findId("order_details_summary"), scroll = findId("order_details_scroll"), actions = findId("order_details_actions");
        assertTrue(summary != null && scroll != null && actions != null, "Order sheet regions missing");
        Rect summaryBounds = new Rect(), scrollBounds = new Rect(), actionsBounds = new Rect();
        summary.getBoundsInScreen(summaryBounds); scroll.getBoundsInScreen(scrollBounds); actions.getBoundsInScreen(actionsBounds);
        float density = activity.getResources().getDisplayMetrics().density;
        assertTrue(summaryBounds.bottom >= scrollBounds.bottom - 2 * density,
                "Empty space remains between the order summary and the footer");
        assertTrue(Math.abs(scrollBounds.bottom - actionsBounds.top) <= 2 * density,
                "Order content and footer must meet without a spacer");
        for (Rect control : new Rect[]{a, b, c, d, e, f})
            assertTrue(Math.abs(control.height() - 48 * density) <= 2 * density, "Order actions must use the compact 48dp height");
        assertTrue(Math.abs(actionsBounds.height() - 186 * density) <= 3 * density,
                "Open-order footer must keep its compact three-row height");
        pass("order_details_no_empty_gap_and_compact_footer");
        pass("order_details_map_four_bid_buttons_accept_and_close"); screenshot("order_details_city_map");
    }
    private BigDecimal displayedPrice(String label) {
        Matcher number = Pattern.compile("[0-9]+(?:[,.][0-9]{1,2})?").matcher(label.replaceAll("[\\s\\p{Zs}]+", ""));
        assertTrue(number.find(), "No price in label: " + label);
        return new BigDecimal(number.group().replace(',', '.'));
    }
    private void assertNoActionConfirmation() {
        for (String title : new String[]{"Принять заказ?", "Предложить ставку AI?", "Предложить свою цену?", "Завершить поездку?"})
            assertTrue(findText(title, false) == null, "Removed action confirmation is still visible: " + title);
    }
    /** Measure the actual Android text layout, rather than merely comparing full-width view bounds. */
    private void assertNavigationCentered() throws Exception {
        final Throwable[] failure = new Throwable[1];
        runOnMainSync(() -> {
            try {
                for (String id : new String[]{"orders_tab", "income_tab", "priority_tab", "payment_tab", "district_tab"}) {
                    int resource = activity.getResources().getIdentifier(id, "id", "ru.drive.demo");
                    ViewGroup item = (ViewGroup) activity.findViewById(resource);
                    assertTrue(item != null && item.getChildCount() == 2, "Missing icon/label pair: " + id);
                    View icon = item.getChildAt(0);
                    assertTrue(item.getChildAt(1) instanceof TextView, "Navigation label is not text: " + id);
                    TextView label = (TextView) item.getChildAt(1);
                    Layout layout = label.getLayout();
                    assertTrue(layout != null && layout.getLineCount() == 1, "Navigation label did not fit one line: " + id);
                    int[] iconPosition = new int[2], labelPosition = new int[2];
                    icon.getLocationOnScreen(iconPosition); label.getLocationOnScreen(labelPosition);
                    float iconCenter = iconPosition[0] + icon.getWidth() / 2f;
                    float glyphCenter = labelPosition[0] + label.getCompoundPaddingLeft() - label.getScrollX()
                            + (layout.getLineLeft(0) + layout.getLineRight(0)) / 2f;
                    float tolerance = 1.5f * activity.getResources().getDisplayMetrics().density;
                    assertTrue(Math.abs(iconCenter - glyphCenter) <= tolerance,
                            "Navigation text center differs from icon for " + id + ": " + glyphCenter + " / " + iconCenter);
                    assertTrue(labelPosition[1] >= iconPosition[1] + icon.getHeight(), "Navigation label overlaps icon: " + id);
                    assertTrue(layout.getEllipsisCount(0) == 0, "Navigation label is truncated: " + id);
                }
            } catch (Throwable error) { failure[0] = error; }
        });
        if (failure[0] != null) throw new IllegalStateException(failure[0].getMessage(), failure[0]);
    }
    private void assertOfferActions() throws Exception {
        await(() -> findId("order_ai_price") != null && findId("order_actions_ai_propose") != null && findId("order_actions_accept") != null
                && findId("order_actions_custom") != null, 10000, "Profitable order controls are missing");
        Rect ai = new Rect(), proposal = new Rect(), accept = new Rect(), custom = new Rect();
        AccessibilityNodeInfo aiNode = findId("order_ai_price"), proposalNode = findId("order_actions_ai_propose"), acceptNode = findId("order_actions_accept"), customNode = findId("order_actions_custom");
        aiNode.getBoundsInScreen(ai); proposalNode.getBoundsInScreen(proposal); acceptNode.getBoundsInScreen(accept); customNode.getBoundsInScreen(custom);
        assertTrue(!aiNode.isClickable() && findId("order_actions_ai_bid") == null, "AI price must be a read-only row, not a button");
        assertTrue(aiNode.getText() != null && aiNode.getText().toString().startsWith("AI ставка: "), "Missing inline AI price");
        assertTrue(acceptNode.isEnabled() && customNode.isEnabled(), "Available order controls are disabled");
        assertTrue(ai.bottom <= accept.top && ai.bottom <= custom.top, "AI bid must appear above both offer buttons");
        assertTrue(ai.right <= proposal.left && Math.abs(ai.exactCenterY() - proposal.exactCenterY()) <= 2,
                "Propose action must sit to the right of the AI price");
        assertTrue(proposal.bottom <= accept.top && proposal.bottom <= custom.top, "AI proposal must appear above accept and custom-price controls");
        if (aiNode.getText().toString().contains("Нет оценки")) assertTrue(!proposalNode.isEnabled(), "Unknown AI price must not be actionable");
        assertTrue(accept.right <= custom.left && Math.abs(accept.top - custom.top) <= 2,
                "Accept and custom-price controls must be side by side");
        assertTrue(ai.left <= accept.left && proposal.right >= custom.right, "AI price row must span the offer controls");
    }

    private AccessibilityNodeInfo availableAIProposal() throws Exception {
        AccessibilityNodeInfo proposal = findEnabledId("order_actions_ai_propose");
        for (int i = 0; proposal == null && i < 12; i++) { scrollForward(); pause(200); proposal = findEnabledId("order_actions_ai_propose"); }
        assertTrue(proposal != null, "Test fixture needs an open order with a valid AI price");
        return proposal;
    }
    private String aiPriceFor(AccessibilityNodeInfo proposal) {
        if (proposal.getText() != null && proposal.getText().toString().replaceAll("[\\s\\p{Zs}]+", "").matches("[0-9]+(?:[,.][0-9]{1,2})?₽"))
            return proposal.getText().toString().trim();
        if (proposal.getText() != null && proposal.getText().toString().startsWith("Предложить AI-ставку "))
            return proposal.getText().toString().replace("Предложить AI-ставку ", "");
        AccessibilityNodeInfo price = find(proposal.getParent(), "ru.drive.demo:id/order_ai_price", null, false);
        assertTrue(price != null && price.getText() != null, "AI offer has no matching displayed price");
        String value = price.getText().toString().replace("AI ставка: ", "");
        assertTrue(!value.contains("Нет оценки") && value.contains("₽"), "AI offer price is unavailable");
        return value;
    }
    private AccessibilityNodeInfo findEnabledId(String id) {
        return findEnabled(automation.getRootInActiveWindow(), "ru.drive.demo:id/" + id);
    }
    private AccessibilityNodeInfo findEnabled(AccessibilityNodeInfo node, String id) {
        if (node == null) return null;
        if (node.isVisibleToUser() && node.isEnabled() && id.equals(node.getViewIdResourceName())) return node;
        for (int i = 0; i < node.getChildCount(); i++) {
            AccessibilityNodeInfo child = node.getChild(i), found = findEnabled(child, id);
            if (found != null) return found;
            if (child != null) child.recycle();
        }
        return null;
    }

    private void assertNotificationSwitch() throws Exception {
        AccessibilityNodeInfo control = findId("status_button");
        assertTrue(control != null && control.isCheckable(), "Notification control is not a switch");
        assertTrue(findId("notification_banner") == null, "Removed notification banner is visible");
        boolean before = control.isChecked();
        assertTrue(findId("active_trip_screen") == null, "Notification toggle is only available outside an active trip");
        clickId("status_button");
        await(() -> findId("status_button") != null && findId("status_button").isEnabled()
                && findId("status_button").isChecked() != before, 45000, "Notification switch state did not change");
        assertTrue(findId("active_trip_screen") == null, "Notification toggle unexpectedly created an active trip");
        assertTrue(findId("notification_banner") == null, "Removed notification banner returned after toggling");
        clickId("status_button");
        await(() -> findId("status_button") != null && findId("status_button").isEnabled()
                && findId("status_button").isChecked() == before, 45000, "Notification preference did not restore");
    }

    private void testDistrictControls() throws Exception {
        clickId("district_tab"); assertNavigationCentered();
        await(() -> findId("district_select") != null && findId("district_select").isEnabled(),
                10000, "District selector is missing or disabled for an available driver");
        String original = textOfId("district_current_zone");
        int current = Integer.parseInt(original.replace("Район ", "").trim());
        String neighbor = "Район " + (current == 57 ? 56 : current + 1);
        clickId("district_select"); clickText(neighbor, true);
        await(() -> neighbor.equals(textOfId("district_current_zone")) && findId("district_select").isEnabled(),
                45000, "Driver district did not change");
        clickId("district_select"); clickText(original, true);
        await(() -> original.equals(textOfId("district_current_zone")) && findId("district_select").isEnabled(),
                45000, "Driver district did not restore");
        assertTrue(findId("district_current_time") != null, "Read-only city time is missing");
        for (String id : new String[]{"simulation_play", "simulation_speed_1", "simulation_speed_10", "simulation_speed_60",
                "simulation_advance_1", "simulation_advance_5", "simulation_date", "simulation_time", "simulation_apply"})
            assertTrue(activity.getResources().getIdentifier(id, "id", "ru.drive.demo") == 0,
                    "Removed simulation control is still bundled: " + id);
        pass("district_selector_without_clock_controls"); screenshot("driver_district"); clickId("orders_tab");
    }
    private void testAudio() throws Exception {
        clickText("▶  Прослушать ответ", true); pause(500);
        await(() -> findText("■  Остановить", false) != null || findText("▶  Прослушать ответ", false) != null,
                45000, "Voice response failed or timed out");
        assertTrue(findText("Не удалось выполнить действие", false) == null, "Audio error dialog visible");
        pass("server_wav_playback_requested");
    }
    private void awaitResult(String title) throws Exception {
        await(() -> findId("assistant_result") != null && findText(title, false) != null, 45000, "Assistant result missing: " + title);
        narrationFinishedAt = 0;
        pause(350);
    }
    private int rideCount() {
        StringBuilder text = new StringBuilder(); collectText(automation.getRootInActiveWindow(), text);
        Matcher matcher = Pattern.compile("(\\d+) завершённых поездок").matcher(text);
        return matcher.find() ? Integer.parseInt(matcher.group(1)) : -1;
    }
    private void collectText(AccessibilityNodeInfo node, StringBuilder output) {
        if (node == null) return;
        if (node.getText() != null && !node.isPassword()) output.append(node.getText()).append('\n');
        for (int i = 0; i < node.getChildCount(); i++) { AccessibilityNodeInfo child = node.getChild(i); collectText(child, output); if (child != null) child.recycle(); }
    }
    private String textOfId(String id) { AccessibilityNodeInfo node = findId(id); return node == null || node.getText() == null ? "" : node.getText().toString(); }
    private AccessibilityNodeInfo findId(String id) { return find(automation == null ? null : automation.getRootInActiveWindow(), "ru.drive.demo:id/" + id, null, false); }
    private AccessibilityNodeInfo findText(String text, boolean prefix) { return find(automation == null ? null : automation.getRootInActiveWindow(), null, text, prefix); }
    private AccessibilityNodeInfo find(AccessibilityNodeInfo node, String id, String text, boolean prefix) {
        if (node == null) return null;
        boolean match = id != null ? id.equals(node.getViewIdResourceName()) : node.getText() != null &&
                (prefix ? node.getText().toString().startsWith(text) : node.getText().toString().equals(text));
        if (node.isVisibleToUser() && match) return node;
        for (int i = 0; i < node.getChildCount(); i++) {
            AccessibilityNodeInfo child = node.getChild(i), found = find(child, id, text, prefix);
            if (found != null) return found;
            if (child != null) child.recycle();
        }
        return null;
    }
    private void setText(String id, String value) throws Exception {
        await(() -> findId(id) != null, 10000, "Input missing: " + id);
        AccessibilityNodeInfo field = findId(id); Bundle bundle = new Bundle();
        bundle.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, value);
        assertTrue(field.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, bundle), "Could not set input " + id);
        pause(180);
    }
    private void clickId(String id) throws Exception {
        await(() -> findId(id) != null, 10000, "View missing: " + id); click(findId(id)); pause(300);
    }
    private void clickText(String text, boolean scroll) throws Exception {
        AccessibilityNodeInfo node = findText(text, false);
        for (int i = 0; node == null && scroll && i < 8; i++) { scrollForward(); pause(250); node = findText(text, false); }
        if (node == null) { await(() -> findText(text, false) != null, 10000, "Text missing: " + text); node = findText(text, false); }
        click(node); pause(300);
    }
    private void click(AccessibilityNodeInfo node) throws Exception {
        for (AccessibilityNodeInfo current = node; current != null; current = current.getParent()) {
            if (current.isClickable() && current.isEnabled()) { assertTrue(current.performAction(AccessibilityNodeInfo.ACTION_CLICK), "Click failed"); return; }
        }
        throw new IllegalStateException("No clickable ancestor");
    }
    private void scrollForward() {
        AccessibilityNodeInfo scroll = scrollable(automation.getRootInActiveWindow());
        if (scroll != null) scroll.performAction(AccessibilityNodeInfo.ACTION_SCROLL_FORWARD);
    }
    private AccessibilityNodeInfo scrollable(AccessibilityNodeInfo node) {
        if (node == null) return null;
        // Prefer the deepest visible scroll container (e.g. the drawer over the order list).
        for (int i = node.getChildCount() - 1; i >= 0; i--) { AccessibilityNodeInfo child = node.getChild(i), found = scrollable(child); if (found != null) return found; if (child != null) child.recycle(); }
        return node.isVisibleToUser() && node.isScrollable() ? node : null;
    }
    private void back() { automation.performGlobalAction(android.accessibilityservice.AccessibilityService.GLOBAL_ACTION_BACK); pause(400); }
    private interface Condition { boolean ready(); }
    private void await(Condition condition, long timeout, String error) throws Exception {
        long end = SystemClock.elapsedRealtime() + timeout;
        while (SystemClock.elapsedRealtime() < end) { if (condition.ready()) return; pause(200); }
        throw new IllegalStateException(error);
    }
    private void assertTrue(boolean condition, String error) { if (!condition) throw new IllegalStateException(error); }
    private void pass(String name) throws Exception { checks.put(new JSONObject().put("name", name).put("status", "passed").put("elapsed_ms", SystemClock.elapsedRealtime() - started)); Bundle status = new Bundle(); status.putString("stream", "PASS " + name + "\n"); sendStatus(0, status); }
    private void pause(long millis) { SystemClock.sleep(millis); }
    private void screenshot(String name) throws Exception {
        if (directory == null || automation == null) return;
        pause(200); Bitmap bitmap = automation.takeScreenshot();
        if (bitmap == null) throw new IllegalStateException("Screenshot unavailable");
        String filename = String.format(java.util.Locale.US, "%02d_%s.png", ++screenshotIndex, name);
        try (FileOutputStream output = new FileOutputStream(new File(directory, filename))) { bitmap.compress(Bitmap.CompressFormat.PNG, 100, output); }
        bitmap.recycle(); screenshots.put(filename);
    }
    private void dumpTree() throws Exception { StringBuilder text = new StringBuilder(); collectText(automation.getRootInActiveWindow(), text); write(new File(directory, "failure_visible_text.txt"), text.toString()); }
    private void write(File file, String value) throws Exception { try (FileOutputStream output = new FileOutputStream(file)) { output.write(value.getBytes(StandardCharsets.UTF_8)); } }
}
