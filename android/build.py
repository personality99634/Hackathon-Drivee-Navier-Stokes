"""Build the dependency-free demo with official Android SDK tools and JDK 17.

This provides an offline build without downloading Gradle/Maven dependencies.
The same source tree can also be opened as a conventional Android Studio project.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import xml.etree.ElementTree as ET
import zipfile

ANDROID = Path(__file__).resolve().parent
ROOT = ANDROID.parent
TOOLS = ROOT / ".tools"
BUILD = ANDROID / "app/build"
WORK = BUILD / "intermediates/manual"
OUTPUT = BUILD / "outputs/apk/debug/app-debug.apk"


def main() -> None:
    sdk = Path(os.environ.get("ANDROID_SDK_ROOT", TOOLS / "android-sdk"))
    javacs = sorted((TOOLS / "jdk17").glob("*/bin/javac.exe"))
    if os.environ.get("JAVA_HOME"):
        jdk = Path(os.environ["JAVA_HOME"])
    elif javacs:
        jdk = javacs[0].parent.parent
    else:
        raise SystemExit(
            "Run scripts/Setup-Android.ps1 first (JDK 17 and Android SDK required)."
        )
    bt = sdk / "build-tools/35.0.0"
    android_jar = sdk / "platforms/android-35/android.jar"
    for required in [jdk / "bin/javac.exe", bt / "aapt2.exe", android_jar]:
        if not required.exists():
            raise SystemExit(
                f"Missing build tool: {required}. Run scripts/Setup-Android.ps1."
            )
    env = os.environ.copy()
    env["JAVA_HOME"] = str(jdk)
    env["PATH"] = str(jdk / "bin") + os.pathsep + env.get("PATH", "")

    def run(*args: object) -> None:
        command = [str(x) for x in args]
        print("Running", Path(command[0]).name, flush=True)
        subprocess.run(command, check=True, env=env, cwd=ANDROID)

    # Remove only our own generated intermediate directory, never source or SDK.
    if WORK.resolve().parent != (BUILD / "intermediates").resolve():
        raise SystemExit("Unexpected build path")
    if WORK.exists():
        shutil.rmtree(WORK)
    for directory in [
        WORK,
        WORK / "gen",
        WORK / "classes",
        WORK / "dex",
        OUTPUT.parent,
    ]:
        directory.mkdir(parents=True, exist_ok=True)

    source = ANDROID / "app/src/main"
    ET.register_namespace("android", "http://schemas.android.com/apk/res/android")
    manifest = ET.parse(source / "AndroidManifest.xml")
    manifest.getroot().set("package", "ru.drive.demo")
    manifest.find("application").set(
        "{http://schemas.android.com/apk/res/android}debuggable", "true"
    )
    manifest.write(WORK / "AndroidManifest.xml", encoding="utf-8", xml_declaration=True)

    run(
        bt / "aapt2.exe",
        "compile",
        "--dir",
        source / "res",
        "-o",
        WORK / "compiled.zip",
    )
    run(
        bt / "aapt2.exe",
        "link",
        "-o",
        WORK / "resources.apk",
        "-I",
        android_jar,
        "--manifest",
        WORK / "AndroidManifest.xml",
        "--java",
        WORK / "gen",
        "--min-sdk-version",
        "26",
        "--target-sdk-version",
        "35",
        "--version-code",
        "28",
        "--version-name",
        "1.27-demo",
        WORK / "compiled.zip",
    )
    sources = sorted((source / "java").rglob("*.java")) + sorted(
        (WORK / "gen").rglob("*.java")
    )
    source_list = WORK / "sources.txt"
    source_list.write_text(
        "\n".join('"' + p.as_posix() + '"' for p in sources), encoding="utf-8"
    )
    boot_classpath = str(bt / "core-lambda-stubs.jar") + os.pathsep + str(android_jar)
    run(
        jdk / "bin/javac.exe",
        "-encoding",
        "UTF-8",
        "-source",
        "8",
        "-target",
        "8",
        "-bootclasspath",
        boot_classpath,
        "-d",
        WORK / "classes",
        "@" + str(source_list),
    )
    run(jdk / "bin/jar.exe", "cf", WORK / "classes.jar", "-C", WORK / "classes", ".")
    run(
        jdk / "bin/java.exe",
        "-cp",
        bt / "lib/d8.jar",
        "com.android.tools.r8.D8",
        "--lib",
        android_jar,
        "--min-api",
        "26",
        "--output",
        WORK / "dex",
        WORK / "classes.jar",
    )
    shutil.copy2(WORK / "resources.apk", WORK / "unsigned.apk")
    with zipfile.ZipFile(WORK / "unsigned.apk", "a") as apk:
        for dex in sorted((WORK / "dex").glob("*.dex")):
            apk.write(dex, dex.name)
        if (source / "assets").is_dir():
            for asset in sorted((source / "assets").rglob("*")):
                if asset.is_file():
                    apk.write(
                        asset,
                        "assets/" + asset.relative_to(source / "assets").as_posix(),
                    )
    key = TOOLS / "demo-debug.keystore"
    TOOLS.mkdir(parents=True, exist_ok=True)
    if not key.exists():
        run(
            jdk / "bin/keytool.exe",
            "-genkeypair",
            "-keystore",
            key,
            "-storepass",
            "android",
            "-keypass",
            "android",
            "-alias",
            "androiddebugkey",
            "-keyalg",
            "RSA",
            "-keysize",
            "2048",
            "-validity",
            "10000",
            "-dname",
            "CN=Android Demo, O=Drive Demo, C=RU",
            "-noprompt",
        )
    run(bt / "zipalign.exe", "-f", "4", WORK / "unsigned.apk", WORK / "aligned.apk")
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
        OUTPUT,
        WORK / "aligned.apk",
    )
    run(
        jdk / "bin/java.exe",
        "-jar",
        bt / "lib/apksigner.jar",
        "verify",
        "--verbose",
        OUTPUT,
    )
    run(bt / "aapt2.exe", "dump", "badging", OUTPUT)
    print(f"\nAPK: {OUTPUT}\nSize: {OUTPUT.stat().st_size:,} bytes", flush=True)


if __name__ == "__main__":
    main()
