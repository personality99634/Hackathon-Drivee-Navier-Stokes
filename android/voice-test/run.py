"""Run the real VoiceController against deterministic microphone/HTTP host doubles.

This verifies ownership and buffering, not Android hardware echo cancellation.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent


def main() -> None:
    bundled = sorted((ROOT / ".tools/jdk17").glob("*/bin/javac.exe"))
    jdk = bundled[0].parent.parent if bundled else Path(os.environ["JAVA_HOME"])
    extension = ".exe" if os.name == "nt" else ""
    build = HERE / "build"
    build.mkdir(parents=True, exist_ok=True)
    production = ROOT / "android/app/src/main/java/ru/drive/demo"
    sources = [production / "VoiceController.java", production / "PcmTransport.java", production / "VoiceUiGuard.java",
               production / "RecordedPlaybackQueue.java", production / "ServerClock.java",
               production / "RecordedSpeech.java",
               production / "ConnectionIdentity.java", production / "RecordedReplyBinding.java", production / "RecordedSessionGate.java",
               *sorted((HERE / "src").rglob("*.java"))]
    subprocess.run([str(jdk / "bin" / ("javac" + extension)), "-encoding", "UTF-8",
                    "-source", "8", "-target", "8", "-d", str(build),
                    *(str(path) for path in sources)], cwd=ROOT, check=True)
    subprocess.run([str(jdk / "bin" / ("java" + extension)), "-ea", "-cp", str(build),
                    "ru.drive.demo.VoiceControllerTest"], cwd=ROOT, check=True)
    subprocess.run([str(jdk / "bin" / ("java" + extension)), "-ea", "-cp", str(build),
                    "ru.drive.demo.VoiceUiGuardTest"], cwd=ROOT, check=True)
    subprocess.run([str(jdk / "bin" / ("java" + extension)), "-ea", "-cp", str(build),
                    "ru.drive.demo.RecordedPlaybackTest"], cwd=ROOT, check=True)
    subprocess.run([str(jdk / "bin" / ("java" + extension)), "-ea", "-cp", str(build),
                    "ru.drive.demo.RecordedSpeechTest"], cwd=ROOT, check=True)
    subprocess.run([str(jdk / "bin" / ("java" + extension)), "-ea", "-cp", str(build),
                    "ru.drive.demo.ConnectionIdentityTest"], cwd=ROOT, check=True)
    subprocess.run([str(jdk / "bin" / ("java" + extension)), "-ea", "-cp", str(build),
                    "ru.drive.demo.RecordedReplyBindingTest"], cwd=ROOT, check=True)
    subprocess.run([str(jdk / "bin" / ("java" + extension)), "-ea", "-cp", str(build),
                    "ru.drive.demo.RecordedSessionGateTest"], cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
