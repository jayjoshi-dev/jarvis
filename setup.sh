#!/usr/bin/env bash
#
# Jarvis setup for macOS and Linux.
#
#   ./setup.sh
#
# Installs into this folder:
#   state/models/    whisper model + Piper voice
#   state/tts-venv/  Python venv with piper-tts (and kokoro-onnx with JARVIS_KOKORO=1)
# and, through your package manager, ffmpeg and whisper.cpp.

set -eu
cd "$(dirname "$0")"

WHISPER_MODEL="${JARVIS_WHISPER_MODEL:-base.en}"
VOICE="${JARVIS_PIPER_VOICE:-en_GB-alan-medium}"

say()  { printf '\033[36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33m  !\033[0m %s\n' "$*"; }

command -v python3 >/dev/null || { warn "python3 not found"; exit 1; }
command -v claude >/dev/null || warn "Claude Code CLI not found: curl -fsSL https://claude.ai/install.sh | bash"

if command -v brew >/dev/null; then
  for pkg in ffmpeg whisper-cpp; do
    brew list "$pkg" >/dev/null 2>&1 || { say "brew install $pkg"; brew install "$pkg"; }
  done
elif command -v apt-get >/dev/null; then
  command -v ffmpeg >/dev/null || { say "apt install ffmpeg"; sudo apt-get install -y ffmpeg python3-venv; }
  command -v whisper-server >/dev/null || warn "build whisper.cpp for speech input: https://github.com/ggml-org/whisper.cpp (put whisper-cli and whisper-server on PATH or in ./bin)"
else
  warn "install ffmpeg and whisper.cpp with your package manager"
fi

mkdir -p state/models

wm="state/models/ggml-$WHISPER_MODEL.bin"
if [ ! -f "$wm" ]; then
  say "downloading whisper model ($WHISPER_MODEL)"
  curl -fL -o "$wm" "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-$WHISPER_MODEL.bin"
fi

[ -x state/tts-venv/bin/python ] || { say "creating TTS venv"; python3 -m venv state/tts-venv; }
say "installing piper-tts"
state/tts-venv/bin/python -m pip install --quiet --upgrade pip piper-tts

IFS=- read -r loc name quality <<EOF
$VOICE
EOF
lang="${loc%%_*}"
base="https://huggingface.co/rhasspy/piper-voices/resolve/main/$lang/$loc/$name/$quality/$VOICE"
for ext in .onnx .onnx.json; do
  out="state/models/$VOICE$ext"
  [ -f "$out" ] || { say "downloading voice $VOICE$ext"; curl -fL -o "$out" "$base$ext"; }
done

# Kokoro: optional, more natural voice (~340MB). JARVIS_KOKORO=1 ./setup.sh
if [ "${JARVIS_KOKORO:-0}" = 1 ]; then
  say "installing kokoro-onnx"
  state/tts-venv/bin/python -m pip install --quiet kokoro-onnx
  kb="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
  [ -f state/models/kokoro.onnx ] || { say "downloading Kokoro model"; curl -fL -o state/models/kokoro.onnx "$kb/kokoro-v1.0.onnx"; }
  [ -f state/models/kokoro-voices.bin ] || curl -fL -o state/models/kokoro-voices.bin "$kb/voices-v1.0.bin"
fi

chmod +x jarvis.sh chromectl mailctl 2>/dev/null || true
echo
say "done. Start Jarvis with:  ./jarvis.sh"
