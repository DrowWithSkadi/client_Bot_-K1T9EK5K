@echo off
cd /d "%~dp0"
if not exist .venv (
  python -m venv .venv
  .venv\Scripts\pip install -r requirements.txt
)
if not exist .env (
  copy .env.example .env
  echo Fill in .env and run again
  notepad .env
  exit /b
)
.venv\Scripts\python bot.py
pause
