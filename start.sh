#!/usr/bin/env bash
# One-click start for macOS and Linux:  ./start.sh
#   ./start.sh --on-boot     also start jobhunt when you log in (macOS)
#   ./start.sh --no-boot     stop starting it at login
# Creates .venv, installs what's needed, checks Ollama, then opens the dashboard.
set -euo pipefail
cd "$(dirname "$0")"
PORT="${JOBHUNT_PORT:-8765}"
PLIST="$HOME/Library/LaunchAgents/com.jobhunt.server.plist"

if [[ "${1:-}" == "--no-boot" ]]; then
  launchctl unload "$PLIST" 2>/dev/null || true; rm -f "$PLIST"; echo "jobhunt won't start at login anymore."; exit 0
fi

PY="$(command -v python3 || true)"
[[ -z "$PY" ]] && { echo "Python 3.10+ is needed: https://www.python.org/downloads/"; exit 1; }
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || { echo "Python 3.10 or newer is needed."; exit 1; }

if [[ ! -d .venv ]]; then echo "Setting up (first run only)..."; "$PY" -m venv .venv; fi
# reinstall only when requirements.txt changes
if [[ ! -f .venv/.installed ]] || [[ requirements.txt -nt .venv/.installed ]]; then
  .venv/bin/pip install -q --upgrade pip && .venv/bin/pip install -q -r requirements.txt && touch .venv/.installed
fi

# Local AI is optional: scoring works without it.
if command -v ollama >/dev/null 2>&1; then
  if ! curl -s -m 2 http://localhost:11434/api/tags >/dev/null; then
    (ollama serve >/dev/null 2>&1 &) ; sleep 2
  fi
  # pick the model size from RAM: 16 GB+ -> 7b, less -> 3b
  if [[ "$(uname)" == "Darwin" ]]; then RAM_GB=$(( $(sysctl -n hw.memsize) / 1073741824 ));
  else RAM_GB=$(( $(awk '/MemTotal/ {print $2}' /proc/meminfo) / 1048576 )); fi
  MODEL="qwen2.5:7b"; [[ "$RAM_GB" -lt 16 ]] && MODEL="qwen2.5:3b"
  ollama list 2>/dev/null | grep -q "nomic-embed-text" || { echo "Downloading embeddings model (small)..."; ollama pull nomic-embed-text; }
  ollama list 2>/dev/null | grep -q "${MODEL%%:*}.*${MODEL##*:}" || { echo "Downloading $MODEL for deep scores and tailoring (one time, a few GB)..."; ollama pull "$MODEL"; }
  if [[ -f config.yaml && "$MODEL" == "qwen2.5:3b" ]] && grep -q "model: qwen2.5:7b" config.yaml; then
    echo "Note: this computer has ${RAM_GB} GB RAM; set deep.model to qwen2.5:3b in Settings or config.yaml."
  fi
else
  echo "Tip: install Ollama (https://ollama.com) for better matching and resume rewording. Everything else works without it."
fi
command -v tectonic >/dev/null 2>&1 || echo "Tip: install Tectonic for tailored PDFs: brew install tectonic"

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
  <key>StandardErrorPath</key><string>$PWD/jobhunt.log</string>
</dict></plist>
PL
  launchctl unload "$PLIST" 2>/dev/null || true; launchctl load "$PLIST"
  echo "jobhunt now starts when you log in. Dashboard: http://localhost:$PORT  (undo: ./start.sh --no-boot)"
  ( sleep 2; open "http://localhost:$PORT" ) & exit 0
fi

exec .venv/bin/python -m jobhunt serve --port "$PORT"
