Standalone native Android UI verification

Optional final-text voice UI regression (new mode, compiled but NOT run here):
  .tools\android-sdk\platform-tools\adb.exe shell am instrument -w -r -e voiceui true -e isolated true -e server http://10.0.2.2:8001 -e pairingcode 914268 -e driver 23357 ru.drive.demo.uitest/ru.drive.demo.uitest.SmokeInstrumentation
Use the isolated test-server setup below. This mode requires an explicit
isolated=true acknowledgement, a private HTTP address on port 8001, and an
unfinished paused CSV day. It refuses the active server port 8000 and public
hostnames. Prepare enough available archive orders for TWO consecutive trips,
including after the first trip advances the simulation clock to its CSV finish.
Do not run it against the shared demonstration database or a tester's session.
The paired driver must initially have no active or queued trip.

This mode invokes MainActivity.executeVoiceUiCommand(String) by reflection on
the Android main thread, supplying finished recognition text. It does NOT send
microphone audio or simulate a successful wake phrase; it does NOT measure ASR,
microphone quality, acoustic echo handling or recognition latency. The existing
activity dispatcher, authenticated /demo/voice-command endpoint, real semantic
router, ordinary acceptance/completion endpoints and rendered UI are exercised.
No production test hooks, fabricated plans/orders or private state assignments
are used. Reflection additionally reads current API/pending/detail identity for
assertions and authenticated read-only server checks.

Checks in voiceui mode:
  - Navigate to income and back to the order feed with final spoken text.
  - Open the exact first rendered card by its accessible CSV order ID.
  - Ask the current district and keep the same order-details window open.
  - Reject 'не принимай первый заказ' without an acceptance request or trip.
  - Hold an actual successful acceptance-plan response in a loopback proxy,
    navigate to income using the real tab, then release the response. The stale
    feed plan must not accept anything; private application state is not faked.
  - Accept the current first order at the passenger price, then complete THAT
    order; no confirmation dialogs or duplicate API submissions are allowed.
  - Submit a spoken explicit price of passenger price +30 for the next first
    order, verify the agreed price and exact order ID, then complete THAT trip.
  - Verify income increments by exactly two completed trips. Successful cleanup
    restores notification/microphone preferences and the direct test-server URL.

Actual microphone capture is temporarily disabled through the regular UI to
prevent ambient speech from mixing with injected final text. Real TTS is allowed
to finish before the next command. Notification polling is disabled through its
ordinary switch so smart-offer overlays do not interrupt this dedicated UI test.
The proxy forwards API content unchanged;
only one completed read-only plan response is held, within the normal timeout.
On failure proxy gates and sockets are released, but a real test trip may remain
active and the saved connection may still point to the closed loopback proxy.
Restore the direct port-8001 test URL and finish that isolated test trip before
rerunning. No automatic cleanup mutation is made after an uncertain failure.
Notification and microphone preferences may also need their usual switches restored.
voiceui and latency are separate modes and cannot be combined. Building the APK
only compiles these checks; a device/emulator is required to execute them.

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

Focused acceptance-latency regression (separate from the full smoke run):
  .tools\android-sdk\platform-tools\adb.exe shell am instrument -w -r -e latency true -e server http://10.0.2.2:8001 -e pairingcode 914268 -e driver 23357 ru.drive.demo.uitest/ru.drive.demo.uitest.SmokeInstrumentation
Use the same isolated, paused CSV run with an available order and a server that
returns trip_snapshot from acceptance and exposes GET /demo/trip-state.
This mode starts a loopback HTTP proxy inside instrumentation. It forwards real
API responses unchanged; no app-private fields, predictions or orders are mocked.
The test temporarily disables the microphone and enables notification polling,
then holds successful /demo/income, /demo/smart-offer and /me/notifications
responses with latches, occupying all three background HTTP workers. It accepts
one real order through the visible UI and requires the accept request and enabled
full-screen trip controls within separate 3-second bounds while those latches
remain closed. The report includes response_to_ready_ms. Fresh /demo/trip-state
responses are also held, so another request cannot hide a missing accept snapshot.
It then delivers the pre-accept full-poll results, checks that the trip never
returns to pending/feed, and releases every gate. Successful cleanup completes
the test trip, restores notification/microphone preferences and reconnects to the
original direct server URL. No multi-minute server timeout is used to create lag.
On failure all gates/sockets close; the test trip may remain active and the saved
server URL may still be the temporary proxy. Restore the real test-server URL in
connection settings and finish that isolated test trip before rerunning.
Building this test APK does not execute this regression: an emulator or device
and the isolated real API are required.

UI regression checks:
  - Waiting-zone, shift-plan, after-dropoff and break results close 5 seconds
    after their narration ends; the daily report closes after 8 seconds.
    Recommendation loading, TTS loading and playback are excluded. Smoke
    watches the real audio button change from loading/Stop to Play or Retry,
    requires the result to remain open during audio, then checks the 5/8-second
    interval with tolerance for accessibility polling. TTS failure or manual
    Stop starts that same interval. Smoke also verifies that manually
    closing a result cannot let its old timer close a replacement assistant
    window. Orders, bid quotes and clarification windows have no auto-close.
    Replay cancels the previous timer; its completion, failure or Stop starts
    a fresh full interval. Closing the window cancels playback and discards
    late audio responses. The smart offer's independent 30-second deadline
    still runs from display and includes narration; it is not changed here.
  - Order, income and assistant result views show revenue without configured
    expense or commission rows. Smoke checks visible recommendation text;
    inspect expanded calculation notes and income rows on the device as well.
  - All assistant banners share the opaque orb and state-specific appearance:
    idle graphite/microphone, listening navy/cyan waveform, acknowledged
    dark teal/three dots with horizontal orb eyes. Check the feed indicator,
    result sheet indicator and smart-offer panel. Acknowledgements display
    the actual request or selected price, not a fixed demonstration amount.
    Connection failures, disabled microphone and retries retain real status
    text. Check narrow widths and large system fonts for readable labels.
  - Verify every available card is included in the displayed count and pickup
    distances are ordered nearest first, with unknown distances last. Check
    that feed cards contain no action buttons and open order details on tap.
    Accepted orders must not appear as a pinned section in the feed.
    Smart-offer reservation uses its separate controls. Compact pickup labels
    retain nearest-first ordering. The floating assistant button is absent;
    the assistant opens from the top microphone indicator instead.
  - Measure real TextView line glyph centers and compare them with icon centers
    for all five navigation items, including District.
  - Open a large order sheet and verify the accessible city map is present.
    The pinned proposal row contains passenger price +30, +50, the AI price,
    and Custom price in that order. Accept and Close span the full width below
    this row. Verify both increment labels against the displayed passenger
    price without pressing them: selecting a fixed bid submits immediately.
    The AI price is visible on the blue proposal button and identified by its
    accessibility description. The map marks the driver and A/B zones.
    The summary must meet the footer without an empty gap. All six open-order
    controls have a compact 48dp height; the footer occupies 186dp including
    its three rows, gaps, and padding. Test a long description on the device
    separately: all text must wrap, the upper region must scroll, and actions
    must remain visible at the bottom with the same height.
    The profitable-orders assistant popup keeps its existing inline AI price
    with a Propose button above its adjacent Accept and Custom price actions.
  - Read the AI proposal prices in the order-details sheet and profitable-orders
    popup. Open custom price, reject zero, and cancel its input. Request the AI
    quote through the assistant. These checks must not accept an order yet.
  - Press the displayed AI proposal once in the profitable-orders popup. It
    must call the real API without a confirmation dialog. Wait for the accepted
    trip with enabled actions, verify its agreed price, and press Complete trip
    once. Completion must also submit directly, without a confirmation dialog.
    The accepted trip must occupy the full activity viewport, with the city
    map, summary, actual accepted price, Skip, and Complete trip controls.
    It must be an activity screen, not an order-details dialog. Back must keep
    this screen visible. The feed, five bottom tabs, menu, notification switch,
    district selector, and bid/accept controls must be absent during the trip.
    Without a reserved next order, completion returns to the available feed;
    no automatic after-dropoff recommendation may appear.
  - Toggle notifications before a trip and assert that the independent trip
    state does not change. The removed top notification banner must remain
    absent with notifications enabled as well as disabled. The switch is not
    shown on the active-trip screen.
  - Change the driver district and restore it. Verify district selection is
    inaccessible during an active trip and that city time is read-only. Removed
    date/time, speed, playback, and manual time-step controls must be absent.
    Start with available archive orders, at least one valid actionable AI price,
    and enough remaining source time in the separate test run. Source data and
    predictions are not fabricated to satisfy these prerequisites.
The default checks assert rendered views and user actions. They do not parse
source text or set application state to simulate a successful wake phrase.
The optional voiceui mode injects finished text at the real activity dispatcher
as described above; it is deliberately not an acoustic/wake test.

Optional playback-control check: add -e audio true.
This also replays a waiting-zone result three seconds into its post-narration
interval, observes Stop, presses it, and requires a fresh 5-second interval.
The old timer must not close replay or its newly started interval. This mode
requires successful real server TTS; no media callbacks or app state are faked.
The normal smoke run accepts either completed TTS or its visible Retry state
as the start of the post-audio interval. It does not force a TTS error, delayed
download or long recording; verify those cases on a device with a controlled
connection as well. The test checks voice controls and the absence of the old
question EditText; it does not inject microphone audio or claim to test real
wake phrase capture.
Additional manual smart-offer checks (not covered by the smoke automation):
  - On separate real CSV orders, check each immediate acceptance path: passenger
    price in the details sheet, +30, +50, AI, and the assistant popup's passenger
    and AI actions. One tap submits the displayed amount and opens the trip;
    no extra Accept/Propose confirmation may appear. For a custom price, the
    existing input is still required: enter a valid amount and press Propose
    once. There must be no second confirmation before submission. Verify the
    accepted price each time; rejected/expired orders must not appear accepted.
    Repeated taps during submission must not create duplicate operations.
  - Press Complete trip once and verify immediate submission. A server error
    must keep the trip pending/reconciled, not locally mark it completed. After
    successful reconciliation, check income increments exactly once and the
    next reserved trip or feed appears according to the real server state.
  - Start from a real CSV order in the isolated simulation. Accept from the
    feed details or assistant result: both must go directly to the same full
    active-trip screen without briefly showing a pinned accepted feed card.
    Use a separately selected order for the second acceptance path.
  - While that trip remains active, trigger and accept a real smart offer.
    A Next order button must appear above the map only after the reservation
    succeeds. Open it: the usual order-details popup must display the queued
    order's map and summary, including its agreed price. Only Close is offered;
    it must not expose another acceptance, price proposal, or trip completion.
    Close and Android Back return to the same current-trip screen. Back again
    must not reach the feed. A rejected or expired reservation must not create
    a Next order button.
  - Complete or Skip the current trip with a reserved order. The server must
    promote that order atomically and the client must show it as the new active
    trip with its accepted price. There must be no intermediate feed or bottom
    navigation and no duplicate completion. The previous Next order button
    disappears once that order becomes current. Complete the promoted trip:
    only when no trip remains should the available feed return.
  - Disconnect the server while a trip is active, including with a reservation.
    The cached current-trip screen must remain visible and must not unlock
    navigation; stale actions must not complete or alter the trip locally.
    Reconnect, restart the app, and return from background: reconcile against
    the real server state and recover the same trip/reservation, or the next
    trip if the server promoted it. Check loading/reconnect states for feed
    flashes and try Back before the first successful state response.
  - On a small screen and with a long real order description, verify that the
    trip summary is readable, the map remains usable, and Complete trip remains
    reachable. Assistant and smart-offer overlays must close back to this same
    trip. Do not inject fake orders or bypass API state to exercise these cases.
  - Use the CSV scenario in docs/smart-notifications.md and the active trip's
    skip action. Confirm map, summary, timer, voice panel, four bids, Accept
    appear in this order; no separate Close/Skip buttons appear.
  - Confirm +30/+50 use the passenger price and blue AI uses the server quote.
    Check the displayed state during TTS, microphone connection, listening,
    submission and network failure. With voice enabled and permission granted,
    confirm the panel says the order is being announced. Speak Accept, a price,
    and Skip separately during narration: none may execute or be replayed as a
    command afterwards. Tapping the voice banner must not bypass narration.
    After playback, wait for the listening state and repeat the response;
    it must submit once without a wake phrase. TTS failure must also open reply
    capture. The deadline remains 30 seconds from display, capped by remaining
    server TTL; ASR connection and TTS download/playback consume this same time.
  - Verify the AudioRecord input stays open across wake -> smart reply -> wake.
    During narration, capture stays warm but recognition is paused and its PCM
    is discarded. During subsequent ASR startup, early PCM uses a bounded
    in-memory queue, not a file;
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
These narration gating and microphone-lifetime checks still require a real
device. Local recognition and parser tests do not prove phone audio routing,
echo suppression or playback-to-listening transitions. Check that narration
and normal model processing do not show a connection-delay warning; a real
blocked upload or disconnected server must still expose its failure state.

Grant RECORD_AUDIO before this unattended UI test to avoid the permission dialog:
  .tools\android-sdk\platform-tools\adb.exe shell pm grant ru.drive.demo android.permission.RECORD_AUDIO
Test actual speech separately: say "Эй, драйви, где выгодный район поблизости?",
wait for the spoken answer, then check pause/resume and background microphone stop.

Collect result.json, screenshots and a text dump if a check failed:
  .tools\android-sdk\platform-tools\adb.exe pull /sdcard/Android/data/ru.drive.demo/files/ui-smoke runs/android_demo/ui-smoke

This uses platform Instrumentation, UiAutomation and optional dispatcher/read-only
reflection in voiceui mode. It has no application test hooks, no direct database
access and no fake predictions. It signs with the
same local debug key as the app. Tests accept and complete a simulated order and
advance the simulation clock, so run against the isolated demo database only.

Recorded scenario mode (1.34):
  adb shell am instrument -w -e recorded true -e isolated true -e server http://10.0.2.2:8002 -e pairingcode YOUR_CODE ru.drive.demo.uitest/.SmokeInstrumentation
Use a separate expendable recorded-server run, started from its panel, with at
least one currently visible CSV order. This mode never starts, pauses or seeks
the recording and never changes the original CSV. It does write test button
commands to that run's separate ledger. It checks read-only driver state,
recorded notifications, explicitly simulated bid acceptance, negative
commands, an accepted full-screen trip that cannot return to the feed, no clock
skip, voice completion, and income explicitly labelled as demo ledger results.
The immutable CSV feed remains separate from the active/queued trip overlay.
Injected text is labelled source=button, not ASR speech.
It does not test microphone accuracy, real playback timing or acoustic routing.
The recorded mode has been compiled; execution still requires an Android device.
Add -e recordedadvice true to also dispatch the seven real assistant buttons
through reflection and check their answer screens against server responses.
This optional pass does not fabricate answers or exercise acoustic ASR.
From 1.30 the recorded test leaves driver input empty unless -e driver is supplied,
and checks that the session uses the canonical driver returned from the CSV.
Manually check all seven assistant response screens and their original 5/8-second
closing delay AFTER recorded audio completion. On any active recorded notice,
check the full smart card, its original 30-second deadline, serial narration,
short reply after narration, bid buttons and queued next-order details. Accepting
or completing these demo trips must not seek, pause or rewrite the CSV timeline.
Add -e recordedsmart true to exercise the next actual CSV notification while
the first demo trip is active. Use -e recordedsmartaction accept or bid for the
passenger price or +30 offer. The test checks the next-order button and details,
waits for the eight-second modal close without losing the queued order, then
waits beyond the source notification TTL, completes the first trip and
checks promotion and completion of the next. Use an expendable run containing
an upcoming notification: the test never inserts or accelerates source events.
From 1.34 this test also injects a stale UI offer after reserving the next order
and verifies that no new smart modal appears while the queue is occupied, with
notifications left enabled. This instrumentation has been compiled, not run
on a device here. Host tests separately cover playback suppression, explicit
command replies and provisional versus confirmed wake activation.
The recorded bid marks simulated_acceptance=true and passenger_accepted=null;
its selected price affects the demo trip ledger, not the historical CSV outcome.

Add -e recordedend true for a separate natural-expiry check. Use an expendable
recording with a visible order and enough time to accept it, but reaching its
natural end within 60 seconds of the expiry wait. The test does not seek time.
It checks the finished-session notice, closed dialogs and voice channel, return
to the feed, retained connection, and refusal to restore the trip on later polls.
This mode ends with that recording's ledger preserved, not falsely completed.
Both recordedend and the updated eight-second modal scenario have been compiled;
execution requires an Android device/emulator.
