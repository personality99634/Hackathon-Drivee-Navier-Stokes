"""Host JVM regression checks for trip-screen navigation state."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
BUILD = HERE / "build"
SOURCE = ROOT / "android/app/src/main/java/ru/drive/demo/TripScreenState.java"


def main() -> None:
    bundled = sorted((ROOT / ".tools/jdk17").glob("*/bin/javac.exe"))
    if bundled:
        jdk = bundled[0].parent.parent
    elif os.environ.get("JAVA_HOME"):
        jdk = Path(os.environ["JAVA_HOME"])
    else:
        raise SystemExit("JDK 17 missing; run scripts/Setup-Android.ps1 first.")
    extension = ".exe" if os.name == "nt" else ""
    javac, java = (jdk / "bin" / (name + extension) for name in ("javac", "java"))
    for path in (javac, java, SOURCE):
        if not path.is_file():
            raise SystemExit(f"Missing {path}")
    BUILD.mkdir(parents=True, exist_ok=True)
    sources = [SOURCE, SOURCE.parent / "SmartOfferPolicy.java", *sorted((HERE / "src").rglob("*.java"))]
    subprocess.run(
        [str(javac), "-encoding", "UTF-8", "--release", "8", "-d", str(BUILD),
         *(str(path) for path in sources)],
        cwd=ROOT, check=True,
    )
    subprocess.run(
        [str(java), "-ea", "-cp", str(BUILD), "ru.drive.demo.TripScreenStateTest"],
        cwd=ROOT, check=True,
    )
    subprocess.run(
        [str(java), "-ea", "-cp", str(BUILD), "ru.drive.demo.SmartOfferPolicyTest"],
        cwd=ROOT, check=True,
    )


if __name__ == "__main__":
    main()
