@echo off
cd /d "%~dp0"
if not exist .env (
  echo Copy .env.example to .env and set BOT_TOKEN and ADMIN_IDS first.
  pause
  exit /b 1
)
if not exist .venv\Scripts\python.exe (
  py -3 -m venv .venv || exit /b 1
)
.venv\Scripts\python.exe -c "import aiohttp; from aiogram.types import InputRichMessage, RichBlockButtons; from cryptography.fernet import Fernet" >nul 2>&1
if errorlevel 1 (
  .venv\Scripts\python.exe -m pip install -r requirements.txt || exit /b 1
)
.venv\Scripts\python.exe main.py
set "BOT_EXIT_CODE=%errorlevel%"
pause
exit /b %BOT_EXIT_CODE%
