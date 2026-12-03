$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
try {
    Add-Type -AssemblyName System.Speech
    $speaker = New-Object System.Speech.Synthesis.SpeechSynthesizer
    $voice = $speaker.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.Name -like 'ru-*' } | Select-Object -First 1
    if ($null -eq $voice) { throw 'No Russian SAPI voice installed.' }
    $speaker.SelectVoice($voice.VoiceInfo.Name)
    [Console]::WriteLine('{"ready":true}')
    while ($null -ne ($line = [Console]::ReadLine())) {
        $request = $null
        try {
            $request = $line | ConvertFrom-Json
            $speaker.SetOutputToWaveFile([string]$request.path)
            $speaker.Speak([string]$request.text)
            $speaker.SetOutputToNull()
            [Console]::WriteLine((@{ id = $request.id; ok = $true } | ConvertTo-Json -Compress))
        } catch {
            $speaker.SetOutputToNull()
            [Console]::WriteLine((@{ id = $request.id; ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress))
        }
    }
} catch {
    [Console]::WriteLine((@{ ready = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress))
} finally {
    if ($null -ne $speaker) { $speaker.Dispose() }
}
