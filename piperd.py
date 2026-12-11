#!/usr/bin/env python3
"""
piperd — a resident Piper voice, so Jarvis never pays the model-load cost.

Runs under state/tts-venv. Loads an ONNX voice once and serves synthesis
over loopback HTTP; swapping voices keeps each loaded model cached.

    state/tts-venv/bin/python piperd.py            # 127.0.0.1:8789

    POST /say   {"text": "...", "voice": "en_GB-alan-medium"}  -> wav bytes
    GET  /voices                                               -> installed
"""

import json
import sys
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

from piper import PiperVoice

ROOT = Path(__file__).resolve().parent
MODELS = ROOT / "state" / "models"
PORT = 8789
DEFAULT = "en_GB-alan-medium"

_cache = {}


def installed():
    return sorted(p.stem for p in MODELS.glob("*.onnx")
                  if (MODELS / (p.stem + ".onnx.json")).exists())


def voice(name):
    name = name or DEFAULT
    if name not in _cache:
        path = MODELS / f"{name}.onnx"
        if not path.exists():
            return None
        _cache[name] = PiperVoice.load(str(path))
    return _cache[name]


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/voices"):
            body = json.dumps({"voices": installed()}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            req = {}
        v = voice(req.get("voice"))
        text = (req.get("text") or "").strip()
        if not v or not text:
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        buf = BytesIO()
        with wave.open(buf, "wb") as w:
            v.synthesize_wav(text[:4000], w)
        data = buf.getvalue()
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    voice(DEFAULT)                      # warm the default before serving
    print(f"piperd ready on {PORT}: {', '.join(installed())}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
