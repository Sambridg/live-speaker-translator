@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
  echo Python was not found. Install Python 3.11 or newer from https://www.python.org/downloads/windows/
  pause
  exit /b 1
)
py -m venv .venv
if errorlevel 1 goto :failed
call .venv\Scripts\python.exe -m pip install --upgrade pip
if errorlevel 1 goto :failed
call .venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 goto :failed
echo.
echo Installation complete. Run start.cmd to launch the translator.
pause
exit /b 0
:failed
echo.
echo Installation failed. Review the error above.
pause
exit /b 1
