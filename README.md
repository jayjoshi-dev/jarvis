# Jarvis

A voice assistant that runs on your own machine. You talk to it in the
browser, it thinks with [Claude Code](https://claude.com/claude-code)
(`claude -p`, on your existing subscription, no API key), and it answers out
loud.

- **Ears:** [whisper.cpp](https://github.com/ggml-org/whisper.cpp) transcribes locally. Your audio never leaves the machine.
- **Voice:** two local neural engines you can switch between in the Voice panel, or by saying "switch to Kokoro":
  - [Piper](https://github.com/rhasspy/piper): fastest (about 0.1s a sentence), a little robotic.
  - [Kokoro](https://github.com/thewh1teagle/kokoro-onnx): more natural, about 0.5s a sentence. Replies are spoken sentence by sentence so it still starts quickly. Optional, about 340MB.

  If neither is set up, it falls back to the OS voice (macOS `say`, Windows SAPI, `espeak` on Linux).
- **Brain:** Claude Code, with a fixed set of tools per turn. Each switch in the UI turns on a named group of tools ("connectors"), so you control what it can reach.
- **Memory:** the conversation is kept in Claude Code's session store and survives restarts. Long-term notes go in `state/memory.md`.
- **Brain graph:** a force-directed graph of any folder you point it at (notes, code, links, imports).

Works on **Windows, macOS and Linux**.

## Requirements

- Python 3.9+
- [Claude Code](https://claude.com/claude-code) installed and signed in (run `claude` once)
- ffmpeg (the setup scripts install it)
- Chrome, Edge or another browser with microphone access

## Windows

```powershell
# 1. Claude Code (skip if you already have it), then run `claude` once to sign in
irm https://claude.ai/install.ps1 | iex

# 2. Get Jarvis
git clone https://github.com/jayjoshi-dev/jarvis.git
cd jarvis

# 3. Install whisper.cpp, ffmpeg, Piper and the models into this folder
powershell -ExecutionPolicy Bypass -File setup.ps1

# 4. Start it (or double-click jarvis.cmd)
.\jarvis.cmd
```

The console opens at <http://127.0.0.1:8787>. Other commands:
`.\jarvis.cmd stop | restart | status | logs`.

## macOS / Linux

```bash
curl -fsSL https://claude.ai/install.sh | bash   # if you don't have Claude Code yet
git clone https://github.com/jayjoshi-dev/jarvis.git
cd jarvis
./setup.sh
./jarvis.sh
```

`./jarvis.sh stop | restart | status | logs`. On macOS, `./jarvis.sh install`
starts it at login.

## Configuration

| Env var | Default | What it does |
|---|---|---|
| `JARVIS_MODEL` | `sonnet` | `opus`, `sonnet`, `haiku` or `fable`. You can also say "change brain to opus". |
| `JARVIS_VOICE` | `en_GB-alan-medium` (`Daniel` on macOS) | Piper voice name, or a macOS `say` voice |
| `JARVIS_PORT` | `8787` | Console port |
| `JARVIS_WHISPER_MODEL` | `base.en` | Model for setup to download (`tiny.en`, `base.en`, `small.en`, ...) |
| `JARVIS_KOKORO` | `0` | Set to `1` to have setup install Kokoro too |
| `JARVIS_PIPER_VOICE` | `en_GB-alan-medium` | Voice for setup to download ([browse voices](https://huggingface.co/rhasspy/piper-voices)) |

## Connectors

| Connector | Platforms | Tools |
|---|---|---|
| Web research | all | WebSearch, WebFetch |
| Files | all | Read, Glob, Grep |
| Memory | all | Read/Write `state/memory.md` |
| Shell | all | Full shell. Be careful with this one. |
| Mac control, Calendar, Music | macOS | AppleScript |
| Mail: read / send | macOS | `mailctl` over Mail.app. Send stays disabled unless you switch it on. |
| Browser: read / act | macOS | `chromectl` over Chrome's AppleScript bridge |
| WhatsApp: read / send | macOS | `chromectl wa` over WhatsApp Web |

The macOS-only connectors are hidden on Windows and Linux. Pull requests for
Windows versions (for example Outlook over COM, or Chrome over CDP) are welcome.

## Privacy

Everything except the Claude call runs locally, and the server only listens on
`127.0.0.1`. Personal state (memory, session ids, logs, models) lives in
`state/`, which is git-ignored.

## License

MIT
