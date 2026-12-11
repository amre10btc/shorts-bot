@echo off
cd /d "%~dp0"
echo === Installing Shorts bot ===
set PY=python
python --version >nul 2>&1
if errorlevel 1 set PY=py
%PY% --version >nul 2>&1
if errorlevel 1 (
  echo Python not found. Installing Python 3.12...
  winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
  echo.
  echo Close this window and run install.bat again.
  pause
  exit /b
)
where ffmpeg >nul 2>&1
if errorlevel 1 (
  echo Installing ffmpeg...
  winget install -e --id Gyan.FFmpeg --accept-source-agreements --accept-package-agreements
)
%PY% -m pip install --upgrade pip
%PY% -m pip install -r requirements.txt
if errorlevel 1 (
  echo Library install failed. Send this screen to Claude.
  pause
  exit /b
)
%PY% -m pip install cryptg
if not exist settings.env copy settings.example.env settings.env >nul
echo.
echo === Done! ===
echo 1. Open settings.env in Notepad and fill in the keys.
echo 2. Run start_bot.bat
notepad settings.env
pause
