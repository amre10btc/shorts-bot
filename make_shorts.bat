@echo off
cd /d "%~dp0"
set PY=python
python --version >nul 2>&1
if errorlevel 1 set PY=py
if "%~1"=="" (
  echo Drag a video file onto this .bat file.
  pause
  exit /b
)
%PY% clipper.py "%~1"
pause
