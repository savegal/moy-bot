#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [[ ! -f .env ]]; then
  echo 'Copy .env.example to .env and configure BOT_TOKEN and ADMIN_IDS' >&2
  exit 1
fi
if [[ ! -x .venv/bin/python ]]; then
  python3 -m venv .venv
fi
if ! .venv/bin/python -c 'import aiohttp; from aiogram.types import InputRichMessage, RichBlockButtons; from cryptography.fernet import Fernet' >/dev/null 2>&1; then
  .venv/bin/python -m pip install -r requirements.txt
fi
exec .venv/bin/python main.py
