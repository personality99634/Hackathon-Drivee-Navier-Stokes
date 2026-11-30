param(
    [switch]$WaitForBoot,
    [switch]$SoftwareOnly,
    [int]$BootTimeoutSeconds = 240
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$sdkRoot = Join-Path $projectRoot '.tools\android-sdk'
$avdRoot = Join-Path $projectRoot '.tools\avd'
$emulatorExe = Join-Path $sdkRoot 'emulator\emulator.exe'
$adbExe = Join-Path $sdkRoot 'platform-tools\adb.exe'
$systemImage = Join-Path $sdkRoot 'system-images\android-35\default\x86_64\system.img'

foreach ($requiredFile in @($emulatorExe, $adbExe, $systemImage)) {
    if (-not (Test-Path -LiteralPath $requiredFile)) {
        throw "Android emulator component is missing: $requiredFile"
    }
}

$avdPath = Join-Path $avdRoot 'DriveDemo.avd'
$userPath = Join-Path $avdRoot 'user'
New-Item -ItemType Directory -Force -Path $avdPath, $userPath | Out-Null
$env:ANDROID_AVD_HOME = $avdRoot
$env:ANDROID_USER_HOME = $userPath
$env:ANDROID_EMULATOR_HOME = Join-Path $userPath 'emulator'
$env:ANDROID_SDK_ROOT = $sdkRoot
$env:ANDROID_HOME = $sdkRoot

$avdIndex = @"
avd.ini.encoding=UTF-8
path=$avdPath
target=android-35
"@
[IO.File]::WriteAllText((Join-Path $avdRoot 'DriveDemo.ini'), $avdIndex, [Text.UTF8Encoding]::new($false))

$configPath = Join-Path $avdPath 'config.ini'
if (-not (Test-Path -LiteralPath $configPath)) {
    $config = @"
AvdId=DriveDemo
PlayStore.enabled=false
abi.type=x86_64
avd.ini.displayname=Drive Demo API 35
avd.ini.encoding=UTF-8
disk.dataPartition.size=2G
fastboot.forceColdBoot=yes
hw.accelerometer=yes
hw.audioInput=no
hw.battery=yes
hw.camera.back=none
hw.camera.front=none
hw.cpu.arch=x86_64
hw.cpu.ncore=4
hw.dPad=no
hw.gps=yes
hw.gpu.enabled=yes
hw.gpu.mode=swiftshader
hw.keyboard=yes
hw.lcd.density=420
hw.lcd.height=2400
hw.lcd.width=1080
hw.mainKeys=no
hw.ramSize=3072
hw.sdCard=no
image.sysdir.1=system-images\android-35\default\x86_64\
runtime.network.latency=none
runtime.network.speed=full
showDeviceFrame=no
skin.dynamic=yes
skin.name=1080x2400
skin.path=_no_skin
tag.display=Default
tag.id=default
vm.heapSize=256
"@
    [IO.File]::WriteAllText($configPath, $config, [Text.UTF8Encoding]::new($false))
}

$serial = 'emulator-5554'
$runningDevices = & $adbExe devices
if ($runningDevices -match '^emulator-5554\s+device') {
    Write-Output 'Drive Demo emulator is already running on emulator-5554.'
} else {
    $accel = if ($SoftwareOnly) { 'off' } else { 'auto' }
    $emulatorArguments = @(
        '-avd', 'DriveDemo', '-port', '5554', '-no-window', '-noaudio',
        '-no-boot-anim', '-no-snapshot', '-gpu', 'swiftshader', '-accel', $accel,
        '-no-metrics', '-camera-back', 'none', '-camera-front', 'none'
    )
    $process = Start-Process -FilePath $emulatorExe -ArgumentList $emulatorArguments `
        -WorkingDirectory $sdkRoot -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $avdRoot 'emulator.stdout.log') `
        -RedirectStandardError (Join-Path $avdRoot 'emulator.stderr.log')
    Write-Output "Started hidden Drive Demo emulator, PID $($process.Id)."
}

if ($WaitForBoot) {
    $deadline = [DateTime]::UtcNow.AddSeconds($BootTimeoutSeconds)
    do {
        try {
            $completed = & $adbExe -s $serial shell getprop sys.boot_completed 2>$null
        } catch {
            $completed = ''
        }
        if ($completed -match '^1') {
            Write-Output 'Android is ready on emulator-5554. Server URL: http://10.0.2.2:8000'
            exit 0
        }
        Start-Sleep -Seconds 2
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Android did not boot within $BootTimeoutSeconds seconds. Check logs in $avdRoot."
}
