"""Compile the standalone, dependency-free UiAutomation instrumentation APK."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import zipfile

TEST = Path(__file__).resolve().parent
ROOT = TEST.parent.parent
TOOLS = ROOT / ".tools"
BUILD = TEST / "build"


def main() -> None:
    sdk = Path(os.environ.get("ANDROID_SDK_ROOT", TOOLS / "android-sdk"))
    javacs = sorted((TOOLS / "jdk17").glob("*/bin/javac.exe"))
    if os.environ.get("JAVA_HOME"):
        jdk = Path(os.environ["JAVA_HOME"])
    elif javacs:
        jdk = javacs[0].parent.parent
    else:
        raise SystemExit("JDK 17 missing; run scripts/Setup-Android.ps1 first.")
    bt = sdk / "build-tools/35.0.0"
    library = sdk / "platforms/android-35/android.jar"
    key = TOOLS / "demo-debug.keystore"
    for required in [jdk / "bin/javac.exe", bt / "aapt2.exe", library, key]:
        if not required.exists():
            raise SystemExit(f"Missing {required}; build the main app first.")
    if BUILD.resolve().parent != TEST.resolve():
        raise SystemExit("Unexpected build path")
    if BUILD.exists():
        shutil.rmtree(BUILD)
    for folder in [BUILD, BUILD / "classes", BUILD / "dex"]:
        folder.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["JAVA_HOME"] = str(jdk)
    env["PATH"] = str(jdk / "bin") + os.pathsep + env.get("PATH", "")

    def run(*args: object) -> None:
        command = [str(arg) for arg in args]
        print("Running", Path(command[0]).name, flush=True)
        subprocess.run(command, cwd=TEST, env=env, check=True)

    run(
        bt / "aapt2.exe",
        "link",
        "-o",
        BUILD / "resources.apk",
        "-I",
        library,
        "--manifest",
        TEST / "AndroidManifest.xml",
        "--min-sdk-version",
        "26",
        "--target-sdk-version",
        "35",
        "--version-code",
        "1",
        "--version-name",
        "1.0",
    )
    sources = sorted((TEST / "src").rglob("*.java"))
    args_file = BUILD / "sources.txt"
    args_file.write_text(
        "\n".join('"' + source.as_posix() + '"' for source in sources), encoding="utf-8"
    )
    run(
        jdk / "bin/javac.exe",
        "-encoding",
        "UTF-8",
        "-source",
        "8",
        "-target",
        "8",
        "-bootclasspath",
        str(bt / "core-lambda-stubs.jar") + os.pathsep + str(library),
        "-d",
        BUILD / "classes",
        "@" + str(args_file),
    )
    run(jdk / "bin/jar.exe", "cf", BUILD / "classes.jar", "-C", BUILD / "classes", ".")
    run(
        jdk / "bin/java.exe",
        "-cp",
        bt / "lib/d8.jar",
        "com.android.tools.r8.D8",
        "--lib",
        library,
        "--min-api",
        "26",
        "--output",
        BUILD / "dex",
        BUILD / "classes.jar",
    )
    shutil.copy2(BUILD / "resources.apk", BUILD / "unsigned.apk")
    with zipfile.ZipFile(BUILD / "unsigned.apk", "a") as apk:
        for dex in sorted((BUILD / "dex").glob("*.dex")):
            apk.write(dex, dex.name)
    run(bt / "zipalign.exe", "-f", "4", BUILD / "unsigned.apk", BUILD / "aligned.apk")
    output = BUILD / "ui-test.apk"
    run(
        jdk / "bin/java.exe",
        "-jar",
        bt / "lib/apksigner.jar",
        "sign",
        "--ks",
        key,
        "--ks-key-alias",
        "androiddebugkey",
        "--ks-pass",
        "pass:android",
        "--key-pass",
        "pass:android",
        "--out",
        output,
        BUILD / "aligned.apk",
    )
    run(
        jdk / "bin/java.exe",
        "-jar",
        bt / "lib/apksigner.jar",
        "verify",
        "--verbose",
        output,
    )
    print(f"Instrumentation APK: {output}", flush=True)


if __name__ == "__main__":
    main()
