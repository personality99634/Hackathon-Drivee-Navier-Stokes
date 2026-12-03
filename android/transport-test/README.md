# PCM transport checks

Run from the project directory:

```powershell
.venv\Scripts\python.exe android/transport-test/run.py
```

The runner compiles the actual app `PcmTransport.java` with the bundled JDK 17
and executes Java assertions on the host. No Android SDK, emulator, live server,
microphone, or network connection is required.

The 19 tests use a deterministic clock and simulated send durations to check:

- Continuous 200 ms capture (6,400 bytes of PCM16 mono at 16 kHz), without waiting
  for an extra batching window on a fast connection.
- Coalescing ten frames into a 64,000-byte request, preserving the FIFO remainder;
  a 50-frame / 320,000-byte capacity includes the request still in flight.
- 0.8–1.2 second round trips and a three-second jitter burst during 30 seconds of
  capture, with ordered delivery and a bounded backlog.
- An additional one-second final-recognition delay after the jitter burst, while
  capture continues: no parallel upload, premature timeout, lost response, or
  discarded queued audio.
- Unchanged retry identity and limits, cancellation, the ten-second oldest-PCM
  age bound, bounded request timeouts, and the smart reply deadline.

These checks cover transport behavior; they do not measure microphone recognition
or the performance of a real mobile connection.
