Run from the project root:

```powershell
.\.venv\Scripts\python.exe android/map-test/run.py
```

The host JVM checks that all district centres fit on a narrow phone, that X/Y
use the same scale, and that positive Y points upward like the server panel.
Coincident driver, pickup and drop-off positions share one centre. These checks
do not replace rendering and gesture checks on an Android device.
