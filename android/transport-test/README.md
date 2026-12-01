# PCM transport checks

Run from the project directory:

```powershell
.venv\Scripts\python.exe android/transport-test/run.py
```

The runner compiles the actual app `PcmTransport.java` with the bundled JDK 17
and executes Java assertions on the host. No Android SDK, emulator, live server,
microphone, or network connection is required.

Tests use a deterministic clock and simulated send durations to check continuous
500 ms capture, 0.8–1.2 second round trips, a three-second delay, packet order,
bounded backlog, retries, cancellation, and the smart reply deadline. These
checks cover transport behavior; they do not measure microphone recognition or
the performance of a real mobile connection.
