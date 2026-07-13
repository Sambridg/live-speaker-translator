@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo The app is not installed yet. Run install.cmd first.
  pause
  exit /b 1
)
start "Live Audio Translator" .venv\Scripts\pythonw.exe app.py
