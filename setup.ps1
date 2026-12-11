# Jarvis setup for Windows.
#
#   powershell -ExecutionPolicy Bypass -File setup.ps1
#
# Installs what Jarvis needs into this folder (nothing system-wide except
# ffmpeg via winget, if you let it):
#   bin\            whisper.cpp prebuilt binaries (speech-to-text)
#   state\models\   whisper model + Piper voice
#   state\tts-venv\ Python venv with piper-tts (and kokoro-onnx with JARVIS_KOKORO=1)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$ProgressPreference = "SilentlyContinue"   # Invoke-WebRequest is 10x slower with the progress bar

function Say($m) { Write-Host "==> $m" -ForegroundColor Cyan }
function Warn($m) { Write-Host "  ! $m" -ForegroundColor Yellow }

$WhisperModel = if ($env:JARVIS_WHISPER_MODEL) { $env:JARVIS_WHISPER_MODEL } else { "base.en" }
$Voice = if ($env:JARVIS_PIPER_VOICE) { $env:JARVIS_PIPER_VOICE } else { "en_GB-alan-medium" }

# ---- python
$py = $null
foreach ($c in @("py", "python", "python3")) {
  if (Get-Command $c -ErrorAction SilentlyContinue) {
    $v = & $c -c "import sys; print(sys.version_info >= (3, 9))" 2>$null
    if ($v -eq "True") { $py = $c; break }
  }
}
if (-not $py) {
  Warn "Python 3.9+ not found. Install it:  winget install Python.Python.3.12"
  exit 1
}
Say "python: $py"

# ---- claude
if (-not (Get-Command claude -ErrorAction SilentlyContinue)) {
  Warn "Claude Code CLI not found. Install it, then sign in once by running 'claude':"
  Warn "  irm https://claude.ai/install.ps1 | iex"
} else {
  Say "claude: $((Get-Command claude).Source)"
}

# ---- ffmpeg (converts browser audio for whisper)
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue) -and -not (Test-Path bin\ffmpeg.exe)) {
  if (Get-Command winget -ErrorAction SilentlyContinue) {
    Say "installing ffmpeg via winget"
    winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
    Warn "open a new terminal afterwards so ffmpeg is on PATH"
  } else {
    Warn "ffmpeg not found. Install it and put ffmpeg.exe on PATH or in .\bin"
  }
}

New-Item -ItemType Directory -Force bin, state\models | Out-Null

# ---- whisper.cpp
if (-not (Test-Path bin\whisper-server.exe)) {
  Say "downloading whisper.cpp for Windows"
  $rel = Invoke-RestMethod https://api.github.com/repos/ggml-org/whisper.cpp/releases/latest
  $asset = $rel.assets | Where-Object { $_.name -eq "whisper-bin-x64.zip" } | Select-Object -First 1
  if (-not $asset) {
    Warn "no whisper-bin-x64.zip in the latest release; download one manually into .\bin"
  } else {
    $zip = "state\whisper.zip"
    Invoke-WebRequest $asset.browser_download_url -OutFile $zip
    $tmp = "state\whisper-unzip"
    Expand-Archive $zip -DestinationPath $tmp -Force
    Get-ChildItem $tmp -Recurse -Include *.exe, *.dll | Copy-Item -Destination bin -Force
    Remove-Item $zip, $tmp -Recurse -Force
  }
}

$wm = "state\models\ggml-$WhisperModel.bin"
if (-not (Test-Path $wm)) {
  Say "downloading whisper model ($WhisperModel)"
  Invoke-WebRequest "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-$WhisperModel.bin" -OutFile $wm
}

# ---- piper
if (-not (Test-Path state\tts-venv\Scripts\python.exe)) {
  Say "creating TTS venv"
  & $py -m venv state\tts-venv
}
Say "installing piper-tts"
& state\tts-venv\Scripts\python.exe -m pip install --quiet --upgrade pip piper-tts

$parts = $Voice -split "-"           # en_GB-alan-medium -> en / en_GB / alan / medium
$lang = $parts[0].Split("_")[0]
$base = "https://huggingface.co/rhasspy/piper-voices/resolve/main/$lang/$($parts[0])/$($parts[1])/$($parts[2])/$Voice"
foreach ($ext in @(".onnx", ".onnx.json")) {
  $out = "state\models\$Voice$ext"
  if (-not (Test-Path $out)) {
    Say "downloading voice $Voice$ext"
    Invoke-WebRequest "$base$ext" -OutFile $out
  }
}

# Kokoro: optional, more natural voice (~340MB).  $env:JARVIS_KOKORO=1; .\setup.ps1
if ($env:JARVIS_KOKORO -eq "1") {
  Say "installing kokoro-onnx"
  & state\tts-venv\Scripts\python.exe -m pip install --quiet kokoro-onnx
  $kb = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
  if (-not (Test-Path state\models\kokoro.onnx)) {
    Say "downloading Kokoro model"
    Invoke-WebRequest "$kb/kokoro-v1.0.onnx" -OutFile state\models\kokoro.onnx
  }
  if (-not (Test-Path state\models\kokoro-voices.bin)) {
    Invoke-WebRequest "$kb/voices-v1.0.bin" -OutFile state\models\kokoro-voices.bin
  }
}

Write-Host ""
Say "done. Start Jarvis with:  .\jarvis.cmd"
