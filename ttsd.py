#!/usr/bin/env python3
"""
ttsd — resident local voices, so Jarvis never pays the model-load cost.

Runs under state/tts-venv and serves two neural engines over loopback HTTP:

  piper   fast (~0.05s a sentence), slightly robotic. One .onnx per voice.
  kokoro  more natural, ~0.5s a sentence. One model, many voices.

Each engine loads on first use and stays cached.

    state/tts-venv/bin/python ttsd.py [--warm kokoro]     # 127.0.0.1:8789

    POST /say     {"text": "...", "engine": "piper|kokoro", "voice": "..."}  -> wav bytes
    GET  /voices  -> {"piper": [...], "kokoro": [...]}
"""

import json
import sys
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODELS = ROOT / "state" / "models"
PORT = 8789
PIPER_DEFAULT = "en_GB-alan-medium"
KOKORO_DEFAULT = "bm_george"
KOKORO_MODEL = MODELS / "kokoro.onnx"
KOKORO_VOICES = MODELS / "kokoro-voices.bin"

_piper = {}
_kokoro = None
_lock = threading.Lock()   # onnxruntime sessions are not safe to load concurrently


# ---- piper -----------------------------------------------------------------

def piper_installed():
    return sorted(p.stem for p in MODELS.glob("*.onnx")
                  if (MODELS / (p.stem + ".onnx.json")).exists())


def piper_wav(text, name):
    name = name if name in piper_installed() else PIPER_DEFAULT
    with _lock:
        if name not in _piper:
            path = MODELS / f"{name}.onnx"
            if not path.exists():
                return None
            from piper import PiperVoice
            _piper[name] = PiperVoice.load(str(path))
    buf = BytesIO()
    with wave.open(buf, "wb") as w:
        _piper[name].synthesize_wav(text, w)
    return buf.getvalue()


# ---- kokoro ----------------------------------------------------------------

def kokoro_available():
    return KOKORO_MODEL.exists() and KOKORO_VOICES.exists()


def kokoro():
    global _kokoro
    with _lock:
        if _kokoro is None and kokoro_available():
            from kokoro_onnx import Kokoro
            _kokoro = Kokoro(str(KOKORO_MODEL), str(KOKORO_VOICES))
    return _kokoro


def kokoro_installed():
    k = kokoro()
    # a/b prefixes are American and British English; the rest are other languages
    return sorted(v for v in k.get_voices() if v[:1] in "ab") if k else []


def kokoro_wav(text, name):
    k = kokoro()
    if not k:
        return None
    name = name or KOKORO_DEFAULT
    if name not in k.get_voices():
        name = KOKORO_DEFAULT
    samples, rate = k.create(text, voice=name, speed=1.0,
                             lang="en-gb" if name.startswith("b") else "en-us")
    pcm = (samples.clip(-1, 1) * 32767).astype("<i2").tobytes()
    buf = BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


# ---- http ------------------------------------------------------------------

class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/voices"):
            body = {"piper": piper_installed(),
                    "kokoro": kokoro_installed() if kokoro_available() else []}
            return self._send(200, json.dumps(body).encode())
        self._send(404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            req = {}
        text = (req.get("text") or "").strip()[:4000]
        if not text:
            return self._send(400)
        try:
            if req.get("engine") == "kokoro":
                data = kokoro_wav(text, req.get("voice"))
            else:
                data = piper_wav(text, req.get("voice"))
        except Exception as e:
            print(f"synth failed: {e}", file=sys.stderr, flush=True)
            data = None
        if not data:
            return self._send(400)
        self._send(200, data, "audio/wav")


if __name__ == "__main__":
    if piper_installed():
        piper_wav("ready", PIPER_DEFAULT)          # warm before serving
    if "--warm" in sys.argv and "kokoro" in sys.argv:
        kokoro_wav("ready", KOKORO_DEFAULT)
    print(f"ttsd ready on {PORT}: piper {len(piper_installed())} voices, "
          f"kokoro {'yes' if kokoro_available() else 'no'}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
