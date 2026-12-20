"""Identify a restart requested by the server's automatic updater."""
from __future__ import annotations

import asyncio
import os
import re
import subprocess

from .alerts import safe_send
from .config import PROJECT_ROOT
from .db import Database


def automatic_deployment_revision() -> str | None:
    if not os.environ.get('INVOCATION_ID'):
        return None
    try:
        updater = subprocess.check_output(
            ['systemctl', 'show', 'aurora-bot-update.service', '-p', 'ActiveState', '--value'],
            text=True, stderr=subprocess.DEVNULL, timeout=2,
        ).strip()
        if updater not in ('activating', 'active'):
            return None
        git = ['git', '-c', f'safe.directory={PROJECT_ROOT}', '-C', str(PROJECT_ROOT)]
        head, target = subprocess.check_output(
            [*git, 'rev-parse', 'HEAD', 'refs/aurora/deploy'],
            text=True, stderr=subprocess.DEVNULL, timeout=2,
        ).splitlines()
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if head == target and re.fullmatch(r'[0-9a-f]{40}', head):
        return head
    return None


async def notify_admins_of_deployment(bot, db: Database, admin_ids: frozenset[int], revision: str):
    text = (f'🔄 <b>Бот автоматически перезапустился</b>\n\n'
            f'Установлена новая версия с GitHub · '
            f'<a href="https://github.com/savegal/moy-bot/commit/{revision}">{revision[:7]}</a>.')
    pending = set(admin_ids)
    for attempt in range(3):
        for admin_id in sorted(pending):
            key = f'auto_deploy_notified:{admin_id}'
            if (await db.setting(key) or {}).get('value') != revision:
                if not await safe_send(bot, admin_id, text):
                    continue
                await db.set_setting(key, revision)
            pending.remove(admin_id)
        if not pending:
            return
        if attempt < 2:
            await asyncio.sleep(30)
