#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f "config.json" ]; then
  echo "[Anima Studio] Creating config.json from config.example.json ..."
  cp config.example.json config.json
  echo "[Anima Studio] Please edit config.json to set your comfyui_dir and optional API keys!"
fi

echo "[Anima Studio] Starting server on http://127.0.0.1:8765 ..."
exec python3 server.py
