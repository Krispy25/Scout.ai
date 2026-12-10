#!/usr/bin/env bash
# Start Scout on macOS and Linux. Use this every time:  ./start.sh
#   ./start.sh --on-boot     also start Scout whenever you log in (macOS)
#   ./start.sh --no-boot     stop starting it at login
# The first run calls ./init.sh to install everything. After that it skips the
# installs, makes sure the local AI (Ollama) is running, and starts Scout.
set -euo pipefail
cd "$(dirname "$0")"
PORT="${SCOUT_PORT:-${JOBHUNT_PORT:-8765}}"
URL="http://localhost:$PORT"
PLIST="$HOME/Library/LaunchAgents/com.jobhunt.server.plist"
say() { printf '  %s\n' "$*"; }
open_url() { if command -v open >/dev/null 2>&1; then open "$1"; elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$1" >/dev/null 2>&1; fi; }

if [[ "${1:-}" == "--no-boot" ]]; then
  launchctl unload "$PLIST" 2>/dev/null || true; rm -f "$PLIST"; say "Scout won't start at login anymore."; exit 0
fi

# already running (another window, or started at login)? just open it
if curl -s -m 2 "$URL/status" 2>/dev/null | grep -q '"running"'; then
  say "Scout is already running at $URL"
  open_url "$URL"; exit 0
fi

# first time (or after deleting .venv): install everything
if [[ ! -f .venv/.init-done ]]; then
  say "First run: installing everything with ./init.sh"
  ./init.sh
fi
# after a git pull that changed requirements.txt
if [[ requirements.txt -nt .venv/.installed ]]; then
  say "Updating Python packages..."
  .venv/bin/python -m pip install -q -r requirements.txt && touch .venv/.installed
fi

# make sure the local AI is up, if you have it
ollama_up() { curl -s -m 2 http://localhost:11434/api/tags >/dev/null 2>&1; }
if command -v ollama >/dev/null 2>&1; then
  if ! ollama_up; then
    say "Starting the local AI (Ollama)..."
    if [[ "$(uname)" == "Darwin" ]] && [[ -d /Applications/Ollama.app ]]; then open -ga Ollama
    else (nohup ollama serve >/dev/null 2>&1 &); fi
    for _ in $(seq 1 15); do ollama_up && break; sleep 1; done
  fi
  if ollama_up; then say "✓ Local AI is running"; else say "! Ollama didn't start; Scout still works, with simpler scoring. Try: ollama serve"; fi
else
  say "! Ollama isn't installed, so Scout uses simpler scoring. Run ./init.sh to add it."
fi

if [[ "${1:-}" == "--on-boot" && "$(uname)" == "Darwin" ]]; then
  mkdir -p "$(dirname "$PLIST")"
  cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.jobhunt.server</string>
  <key>WorkingDirectory</key><string>$PWD</string>
  <key>ProgramArguments</key><array>
    <string>$PWD/.venv/bin/python</string><string>-m</string><string>jobhunt</string>
    <string>serve</string><string>--no-browser</string><string>--port</string><string>$PORT</string>
  </array>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>$PATH</string></dict>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>StandardErrorPath</key><string>$PWD/scout.log</string>
</dict></plist>
PL
  launchctl unload "$PLIST" 2>/dev/null || true; launchctl load "$PLIST"
  for _ in $(seq 1 15); do curl -s -m 1 "$URL/status" >/dev/null 2>&1 && break; sleep 1; done
  say "Scout is running at $URL and now starts whenever you log in. (Undo: ./start.sh --no-boot)"
  open_url "$URL"; exit 0
fi

exec .venv/bin/python -m jobhunt serve --port "$PORT"
