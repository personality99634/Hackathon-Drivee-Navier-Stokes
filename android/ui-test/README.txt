Standalone native Android UI verification

Build after building the main app:
  .venv\Scripts\python.exe android\ui-test\build.py

Install both APKs with the same workspace debug key:
  .tools\android-sdk\platform-tools\adb.exe install -r android\app\build\outputs\apk\debug\app-debug.apk
  .tools\android-sdk\platform-tools\adb.exe install -r android\ui-test\build\ui-test.apk

Start a separate test server against its own database, not the phone's active session:
  .venv\Scripts\python.exe -m driver_demand.demo_server --db data/ui-test-server/city-demo.sqlite3 --host 127.0.0.1 --port 8001 --pairing-code 914268
This copies the source archive on its first run. Reusing that test database keeps
previous simulated trips; the test compares income to the starting ride count.
Before instrumentation, use the server panel to select and pause at a CSV time
with actionable completed-in-archive orders. Select the driver district in the
Android District tab. The initial midnight boundary may have no orders;
the test needs available AI-priced offers and does not fabricate them.

Run against that isolated server:
  .tools\android-sdk\platform-tools\adb.exe shell am instrument -w -r -e server http://10.0.2.2:8001 -e pairingcode 914268 -e driver 23357 ru.drive.demo.uitest/ru.drive.demo.uitest.SmokeInstrumentation

UI regression checks for APK 1.18:
  - All assistant banners share the opaque orb and state-specific appearance:
    idle graphite/microphone, listening navy/cyan waveform, acknowledged
    dark teal/three dots with horizontal orb eyes. Check the feed indicator,
    result sheet indicator and smart-offer panel. Acknowledgements display
    the actual request or selected price, not a fixed demonstration amount.
    Connection failures, disabled microphone and retries retain real status
    text. Check narrow widths and large system fonts for readable labels.
  - Verify every available card is included in the displayed count and pickup
    distances are ordered nearest first, with unknown distances last. Check
    that the active trip has its own section before the available feed and
    feed cards contain no action buttons and open order details on tap.
    Smart-offer reservation uses its separate controls. Compact pickup labels
    retain nearest-first ordering. The floating assistant button is absent;
    the assistant opens from the top microphone indicator instead.
  - Measure real TextView line glyph centers and compare them with icon centers
    for all five navigation items, including District.
  - Open a large order sheet and verify the accessible city map is present.
    The pinned proposal row contains passenger price +30, +50, the AI price,
    and Custom price in that order. Accept and Close span the full width below
    this row. Verify both increments against the displayed passenger price;
    open/cancel their own-price confirmations and check the confirmed amount.
    The AI price is visible on the blue proposal button and identified by its
    accessibility description. The map marks the driver and A/B zones.
    The summary must meet the footer without an empty gap. All six open-order
    controls have a compact 48dp height; the footer occupies 186dp including
    its three rows, gaps, and padding. Test a long description on the device
    separately: all text must wrap, the upper region must scroll, and actions
    must remain visible at the bottom with the same height.
    The profitable-orders assistant popup keeps its existing inline AI price
    with a Propose button above its adjacent Accept and Custom price actions.
  - Open/cancel acceptance, open custom price, reject a zero price, request the
    AI quote through the assistant, and open/cancel AI proposal confirmation
    from both the order-details sheet and the profitable-orders popup.
  - Propose the displayed AI price from the popup, accept it through the real
    API, verify the accepted trip retains that price, and complete the trip.
    Missing AI prices and already accepted orders must not allow an AI proposal.
    The active-trip sheet retains the manual after-dropoff forecast. Completing
    the trip closes its sheet and does not open an automatic recommendation.
  - Toggle notifications both before and during a trip and assert that the
    independent trip state does not change. The removed top notification banner
    must remain absent with notifications enabled as well as disabled.
  - Change the driver district and restore it. Verify district selection is
    disabled during an active trip and that city time is read-only. Removed
    date/time, speed, playback, and manual time-step controls must be absent.
    Start with available archive orders, at least one valid actionable AI price,
    and enough remaining source time in the separate test run. Source data and
    predictions are not fabricated to satisfy these prerequisites.
The checks assert rendered views and user actions. They do not parse source text
or set application state to simulate a successful wake phrase.

Optional playback-control check: add -e audio true.
The test checks voice controls and the absence of the old question EditText;
it does not inject microphone audio or claim to test real wake phrase capture.
Additional manual smart-offer checks (not covered by the smoke automation):
  - Use the CSV scenario in docs/smart-notifications.md and the active trip's
    skip action. Confirm map, summary, timer, voice panel, four bids, Accept
    appear in this order; no separate Close/Skip buttons appear.
  - Confirm +30/+50 use the passenger price and blue AI uses the server quote.
    Check the displayed state during TTS, microphone connection, listening,
    submission and network failure. With voice enabled and permission granted,
    confirm microphone capture is ready before smart TTS starts. Speak Accept,
    a price, and Skip separately while the offer is still being spoken. Each
    recognized reply must interrupt playback and submit once without a wake
    phrase; responses after playback must work as well. The deadline stays at
    the original 20 seconds, including ASR connection and TTS download time.
  - Verify the AudioRecord input stays open across wake -> smart reply -> wake.
    During ASR startup, early PCM uses a bounded in-memory queue, not a file;
    test a prompt answer while the ASR connection is still being established.
    Retry/expiry must not submit stale audio to the next offer or driver.
    Hardware acoustic echo cancellation and noise suppression are enabled
    where supported. Test with the phone speaker at realistic volumes and
    without speaking: the announcement itself must never submit a response.
  - Open custom price, reject zero, cancel and confirm listening resumes.
    Recognition/transport pauses during custom price, button submission and
    an ordinary assistant recommendation. The input stays open and discards
    those frames; speech from the pause must not become a later command.
    On a separate offer leave custom price open until expiry; both windows
    must close within the original deadline and return to wake listening.
    Backgrounding, microphone off and server disconnect must fully release
    the microphone; returning to the foreground must not revive an old offer.
  - Check a missing map/retry, long description, narrow screen, keyboard,
    backgrounding and simulation reset. Map loading must not reset the timer.
These simultaneous-speech and microphone-lifetime checks still require a real
device. Synthetic SAPI -> Vosk tests verify recognition and conservative command
parsing; they do not prove phone echo cancellation or acoustic barge-in.

Grant RECORD_AUDIO before this unattended UI test to avoid the permission dialog:
  .tools\android-sdk\platform-tools\adb.exe shell pm grant ru.drive.demo android.permission.RECORD_AUDIO
Test actual speech separately: say "Эй, драйви, где выгодный район поблизости?",
wait for the spoken answer, then check pause/resume and background microphone stop.

Collect result.json, screenshots and a text dump if a check failed:
  .tools\android-sdk\platform-tools\adb.exe pull /sdcard/Android/data/ru.drive.demo/files/ui-smoke runs/android_demo/ui-smoke

This uses platform Instrumentation and UiAutomation only. It has no application
test hooks, no direct database access and no fake predictions. It signs with the
same local debug key as the app. Tests accept and complete a simulated order and
advance the simulation clock, so run against the isolated demo database only.
