@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist "config.json" (
    echo [Anima Studio] Creating config.json from config.example.json ...
    copy /Y "config.example.json" "config.json" >nul
    echo [Anima Studio] Please edit config.json to set your comfyui_dir and optional API keys!
)

echo [Anima Studio] Starting server on http://127.0.0.1:8765 ...
python server.py
pause
