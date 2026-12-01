@echo off
cd /d "%~dp0"
if not exist ".python\.ready" (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1"
  if errorlevel 1 (
    pause
    exit /b 1
  )
)
".python\python.exe" bot.py
