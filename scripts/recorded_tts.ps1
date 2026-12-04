$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
try {
    Add-Type -AssemblyName System.Speech
    # Events arrive on System.Speech worker threads. A compiled delegate owns
    # the list; PowerShell scriptblock callbacks have no runspace there.
    Add-Type -ReferencedAssemblies System.Speech -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Speech.Synthesis;
public sealed class RecordedWordTiming {
    public int character_position { get; set; }
    public int character_count { get; set; }
    public double audio_position_ms { get; set; }
}
public sealed class RecordedWordCapture : IDisposable {
    private readonly SpeechSynthesizer speaker;
    private readonly object gate = new object();
    private readonly List<RecordedWordTiming> words = new List<RecordedWordTiming>();
    public RecordedWordCapture(SpeechSynthesizer value) {
        speaker = value;
        speaker.SpeakProgress += OnProgress;
    }
    private void OnProgress(object sender, SpeakProgressEventArgs args) {
        lock (gate) words.Add(new RecordedWordTiming {
            character_position = args.CharacterPosition,
            character_count = args.CharacterCount,
            audio_position_ms = args.AudioPosition.TotalMilliseconds
        });
    }
    public void Reset() { lock (gate) words.Clear(); }
    public RecordedWordTiming[] Snapshot() { lock (gate) return words.ToArray(); }
    public void Dispose() { speaker.SpeakProgress -= OnProgress; }
}
'@
    $speaker = New-Object System.Speech.Synthesis.SpeechSynthesizer
    $capture = New-Object RecordedWordCapture($speaker)
    $voice = $speaker.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Culture.Name -like 'ru-*' } | Select-Object -First 1
    if ($null -eq $voice) { throw 'No Russian SAPI voice installed.' }
    $speaker.SelectVoice($voice.VoiceInfo.Name)
    # Keep event AudioPosition and WAV samples in the same 16-kHz format.
    # Some SAPI voices otherwise expose native stream positions while the
    # default WAV writer resamples to 22.05 kHz.
    $format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(
        16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
        [System.Speech.AudioFormat.AudioChannel]::Mono)
    [Console]::WriteLine('{"ready":true}')
    while ($null -ne ($line = [Console]::ReadLine())) {
        $request = $null
        try {
            $request = $line | ConvertFrom-Json
            $capture.Reset()
            $speaker.SetOutputToWaveFile([string]$request.path, $format)
            $speaker.Speak([string]$request.text)
            $speaker.SetOutputToNull()
            [Console]::WriteLine((@{ id = $request.id; ok = $true; words = @($capture.Snapshot()) } | ConvertTo-Json -Compress -Depth 5))
        } catch {
            $speaker.SetOutputToNull()
            [Console]::WriteLine((@{ id = $request.id; ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress))
        }
    }
} catch {
    [Console]::WriteLine((@{ ready = $false; error = $_.Exception.Message } | ConvertTo-Json -Compress))
} finally {
    if ($null -ne $capture) { $capture.Dispose() }
    if ($null -ne $speaker) { $speaker.Dispose() }
}
