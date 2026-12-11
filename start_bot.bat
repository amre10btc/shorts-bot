@echo off
cd /d "%~dp0"
set PY=python
python --version >nul 2>&1
if errorlevel 1 set PY=py
title Shorts bot - do not close
:loop
%PY% bot.py
if %errorlevel%==3 (
  echo Restarting after update...
  goto loop
)
pause
