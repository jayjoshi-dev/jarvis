#!/usr/bin/env bash
#
# Jarvis control script.
#
#   ./jarvis.sh            start it and open the console
#   ./jarvis.sh stop       shut it down
#   ./jarvis.sh restart
#   ./jarvis.sh status     what is running, on which ports
#   ./jarvis.sh logs       follow the log
#   ./jarvis.sh install    start automatically at login
#   ./jarvis.sh uninstall  stop starting at login
#
# Env:  JARVIS_MODEL=opus|sonnet|haiku|fable   JARVIS_VOICE=<name>

set -eu
cd "$(dirname "$0")"

DIR="$(pwd)"
URL="http://127.0.0.1:8787"
LOG="$DIR/state/server.log"
PIDF="$DIR/state/jarvis.pid"
PLIST="$HOME/Library/LaunchAgents/com.jarvis.console.plist"
PORTS="8787 8788 8789"   # console · whisper · piper

mkdir -p state

open_url() {
  if command -v open >/dev/null; then open "$1"
  elif command -v xdg-open >/dev/null; then xdg-open "$1" >/dev/null 2>&1 &
  else echo "open $1 in your browser"; fi
}

running() {
  [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF" 2>/dev/null)" 2>/dev/null
}

stop_all() {
  if running; then
    kill -TERM "$(cat "$PIDF")" 2>/dev/null || true
    for _ in $(seq 20); do running || break; sleep 0.25; done
  fi
  # the server shuts its children down on SIGTERM; sweep anything left over
  pkill -f "$DIR/server.py" 2>/dev/null || true
  pkill -f "$DIR/piperd.py" 2>/dev/null || true
  for p in $PORTS; do
    lsof -ti "tcp:$p" 2>/dev/null | xargs -r kill -9 2>/dev/null || true
  done
  rm -f "$PIDF"
}

start() {
  command -v claude >/dev/null || { echo "claude CLI not on PATH — install Claude Code first."; exit 1; }
  if running; then
    echo "already running (pid $(cat "$PIDF")) — $URL"
    open_url "$URL"; exit 0
  fi
  stop_all   # clear any stale port holders
  : > "$LOG"
  nohup python3 server.py >>"$LOG" 2>&1 &
  echo $! > "$PIDF"

  printf "starting"
  for _ in $(seq 60); do
    if curl -sf --max-time 1 "$URL/api/state" >/dev/null 2>&1; then
      echo " — ready"
      sed -n '2,12p' "$LOG" 2>/dev/null || true
      open_url "$URL"
      exit 0
    fi
    printf "."; sleep 0.5
  done
  echo " — did not come up in 30s. Last log lines:"
  tail -15 "$LOG"
  exit 1
}

case "${1:-start}" in
  start) start ;;

  stop)
    stop_all
    echo "stopped"
    ;;

  restart)
    stop_all
    exec "$0" start
    ;;

  status)
    if running; then
      echo "running  pid $(cat "$PIDF")"
    else
      echo "not running"
    fi
    for p in $PORTS; do
      case $p in
        8787) n="console" ;; 8788) n="whisper" ;; *) n="piper" ;;
      esac
      if lsof -ti "tcp:$p" >/dev/null 2>&1; then
        printf "  %-8s :%s  up\n" "$n" "$p"
      else
        printf "  %-8s :%s  down\n" "$n" "$p"
      fi
    done
    curl -sf --max-time 2 "$URL/api/state" 2>/dev/null | python3 -c "
import sys, json
d = json.load(sys.stdin)
print(f\"  model {d['model']} · voice {d['voice']} · speech {'on' if d['stt'] else 'off'}\")
on = [c['name'] for c in d['connectors'] if c['on']]
print('  capabilities:', ', '.join(on) if on else 'none')" 2>/dev/null || true
    ;;

  logs) tail -f "$LOG" ;;

  install)
    [ "$(uname)" = Darwin ] || { echo "install uses launchd and is macOS-only; use a systemd user unit on Linux."; exit 1; }
    cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.jarvis.console</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>$DIR/server.py</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
</dict>
</plist>
PLIST
    launchctl unload "$PLIST" 2>/dev/null || true
    launchctl load "$PLIST"
    echo "installed — Jarvis now starts at login and restarts if it crashes."
    echo "console: $URL"
    ;;

  uninstall)
    launchctl unload "$PLIST" 2>/dev/null || true
    rm -f "$PLIST"
    echo "uninstalled — no longer starts at login. Use ./jarvis.sh stop to stop it now."
    ;;

  *)
    sed -n '3,14p' "$0" | sed 's/^# \{0,1\}//'
    ;;
esac
