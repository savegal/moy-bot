"""Lifecycle, webhook processing, and cached Bot clients for Stars receiver bots."""
from __future__ import annotations

import asyncio
from html import escape
import logging
import sqlite3
from time import monotonic

import aiohttp
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TEST
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Update
from pydantic import ValidationError

from .alerts import safe_send
from .config import Config
from .db import Database, in_seconds, now
from .legal import get_terms_of_service
from .service import Shop
from .stars_security import (
    TokenVault,
    VaultDecryptError,
    VaultError,
    VaultStatus,
    check_vault_status,
    extract_bot_id,
    generate_webhook_secret,
    redact_secrets,
)
from .ui import kb

log = logging.getLogger(__name__)

STARS_ALLOWED_UPDATES = ['pre_checkout_query', 'message']
RECEIVER_STATUSES = ('active', 'paused', 'reserve', 'archived')
ROUTING_MODES = {
    'main': 'Основной бот (исторический)',
    'single': 'Одна выбранная касса',
    'round_robin': 'Равномерное распределение',
}
_SUPPORT_STATE_TTL = 15 * 60
_PROCESSING_STALE_SECONDS = 120


class StarsReceiverError(RuntimeError):
    """Domain error for Stars receiver setup or runtime operations."""


class InvalidUpdate(StarsReceiverError):
    """Webhook payload failed validation and should return HTTP 400."""


class RetryablePaymentError(StarsReceiverError):
    """Transient failure (e.g. SQLite locked) — webhook should return HTTP 503."""


class ForeignWebhookError(StarsReceiverError):
    """Raised when a bot already has a webhook pointing to a different URL."""

    def __init__(self, bot_id: int, existing_url: str):
        self.bot_id = bot_id
        self.existing_url = existing_url
        super().__init__(f'У бота {bot_id} уже установлен другой webhook.')


def receiver_webhook_url(public_base_url: str, bot_id: int) -> str:
    return f"{public_base_url.rstrip('/')}/webhooks/stars/{bot_id}"


async def _safe_close_bot(bot: Bot | None) -> None:
    if bot is None:
        return
    session = getattr(bot, 'session', None)
    close = getattr(session, 'close', None)
    if callable(close):
        try:
            await close()
        except Exception:
            log.debug('Error closing receiver bot session', exc_info=True)


class StarsReceivers:
    """Manages encrypted Stars receiver bots, reused HTTP clients, and webhook dispatch."""

    def __init__(self, config: Config, db: Database, shop: Shop, *, bot_factory=None):
        self.config = config
        self.db = db
        self.shop = shop
        self._bot_factory = bot_factory
        self._bots: dict[int, Bot] = {}
        self._bot_locks: dict[int, asyncio.Lock] = {}
        self._update_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._bg_tasks: set[asyncio.Task] = set()
        self._support_prompts: dict[tuple[int, int], float] = {}
        self._main_username: str = ''
        try:
            self._main_bot_id: int | None = extract_bot_id(config.token)
        except ValueError:
            self._main_bot_id = None

    @property
    def main_bot_id(self) -> int | None:
        return self._main_bot_id

    def set_main_bot_info(self, bot_id: int, username: str = '') -> None:
        self._main_bot_id = bot_id
        if username:
            self._main_username = username.lstrip('@')

    def vault_status(self) -> VaultStatus:
        return check_vault_status(self.config.stars_bot_key, self.config.stars_bot_key_file)

    def _vault(self) -> TokenVault:
        try:
            return TokenVault.from_config(self.config.stars_bot_key, self.config.stars_bot_key_file)
        except VaultError as exc:
            raise StarsReceiverError(str(exc)) from None

    def _make_bot(self, token: str) -> Bot:
        if self._bot_factory is not None:
            return self._bot_factory(token)
        session = AiohttpSession(api=TEST) if self.config.telegram_test_mode else None
        return Bot(
            token,
            session=session,
            default=DefaultBotProperties(parse_mode='HTML', protect_content=True),
        )

    def _bot_lock(self, bot_id: int) -> asyncio.Lock:
        lock = self._bot_locks.get(bot_id)
        if lock is None:
            lock = asyncio.Lock()
            self._bot_locks[bot_id] = lock
        return lock

    def _update_lock(self, bot_id: int, update_id: int) -> asyncio.Lock:
        key = (bot_id, update_id)
        lock = self._update_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._update_locks[key] = lock
        return lock

    async def get_receiver(self, bot_id: int) -> dict | None:
        return await self.db.read('SELECT * FROM stars_receivers WHERE bot_id=?', (bot_id,))

    async def list_receivers(self, *, include_archived: bool = True) -> list[dict]:
        where = '' if include_archived else "WHERE status!='archived'"
        return await self.db.read(
            f"SELECT * FROM stars_receivers {where} ORDER BY status='active' DESC, created_at ASC, bot_id ASC",
            many=True,
        )

    async def routing_settings(self) -> dict:
        rows = await self.db.read(
            "SELECT key, value FROM settings WHERE key IN "
            "('stars_routing_mode', 'stars_selected_bot_id', 'stars_rr_last_bot_id', 'stars_allow_main_fallback')",
            many=True,
        )
        cfg = {r['key']: r['value'] for r in rows}
        mode = cfg.get('stars_routing_mode') or 'main'
        linked = bool(await self.db.read("SELECT 1 FROM stars_receivers WHERE status!='archived' LIMIT 1"))
        if not linked:
            mode = 'main'
        elif mode not in ('single', 'round_robin'):
            mode = 'single'
        try:
            selected_id = int(cfg.get('stars_selected_bot_id') or 0)
        except (TypeError, ValueError):
            selected_id = 0
        return {
            'mode': mode,
            'selected_bot_id': selected_id,
            'allow_main_fallback': not linked,
            'linked_receivers': linked,
        }

    async def get_bot(self, bot_id: int) -> Bot:
        if bot_id <= 0:
            raise StarsReceiverError('Неверный идентификатор кассы.')
        cached = self._bots.get(bot_id)
        if cached is not None:
            return cached
        async with self._bot_lock(bot_id):
            cached = self._bots.get(bot_id)
            if cached is not None:
                return cached
            row = await self.get_receiver(bot_id)
            if not row:
                raise StarsReceiverError(f'Касса {bot_id} не найдена.')
            vault = self._vault()
            try:
                token = vault.decrypt(row['token_encrypted'])
            except VaultDecryptError as exc:
                raise StarsReceiverError(str(exc)) from None
            bot = self._make_bot(token)
            self._bots[bot_id] = bot
            return bot

    async def _evict_bot(self, bot_id: int) -> None:
        old = self._bots.pop(bot_id, None)
        await _safe_close_bot(old)

    async def probe_public_health(self, *, timeout: float = 4.0) -> tuple[bool, str]:
        """Check whether PUBLIC_BASE_URL/health responds with HTTP 200 ok (no redirects)."""
        if not self.config.public_https_configured:
            return False, 'не задан HTTPS PUBLIC_BASE_URL'
        url = f"{self.config.public_base_url.rstrip('/')}/health"
        try:
            client_timeout = aiohttp.ClientTimeout(total=timeout)
            async with aiohttp.ClientSession(timeout=client_timeout) as session:
                async with session.get(url, allow_redirects=False) as resp:
                    if resp.status != 200:
                        return False, f'HTTP {resp.status}'
                    body = await resp.text(encoding='utf-8', errors='replace')
                    if 'ok' in body.lower():
                        return True, '200 OK'
                    return False, 'неожиданный ответ /health'
        except asyncio.TimeoutError:
            return False, 'таймаут соединения'
        except (aiohttp.ClientError, OSError) as exc:
            return False, f'недоступен ({type(exc).__name__})'

    async def _check_and_install_webhook(
        self,
        bot: Bot,
        bot_id: int,
        webhook_secret: str,
        *,
        confirm_foreign_webhook: bool = False,
    ) -> dict:
        if not self.config.public_https_configured:
            raise StarsReceiverError('В .env не настроен корректный HTTPS PUBLIC_BASE_URL для webhook.')
        expected_url = receiver_webhook_url(self.config.public_base_url, bot_id)
        try:
            current = await bot.get_webhook_info(request_timeout=8)
        except Exception as exc:
            raise StarsReceiverError(f'Не удалось проверить текущий webhook: {type(exc).__name__}') from None
        current_url = (getattr(current, 'url', '') or '').strip()
        if current_url and current_url != expected_url and not confirm_foreign_webhook:
            raise ForeignWebhookError(bot_id, current_url)
        try:
            await bot.set_webhook(
                url=expected_url,
                allowed_updates=STARS_ALLOWED_UPDATES,
                secret_token=webhook_secret,
                drop_pending_updates=False,
                request_timeout=10,
            )
            verified = await bot.get_webhook_info(request_timeout=8)
        except Exception as exc:
            raise StarsReceiverError(f'Не удалось настроить webhook: {type(exc).__name__}') from None
        verified_url = (getattr(verified, 'url', '') or '').strip()
        if verified_url != expected_url:
            raise StarsReceiverError('Telegram не подтвердил адрес webhook после установки.')
        allowed = list(getattr(verified, 'allowed_updates', None) or [])
        updates_ok = not allowed or all(u in allowed for u in STARS_ALLOWED_UPDATES)
        if not updates_ok:
            raise StarsReceiverError(
                'Telegram не включил нужные allowed_updates (pre_checkout_query, message).'
            )
        return {
            'url': verified_url,
            'pending_update_count': int(getattr(verified, 'pending_update_count', 0) or 0),
            'allowed_updates': allowed or list(STARS_ALLOWED_UPDATES),
            'updates_ok': updates_ok,
        }

    async def _check_stars_api(self, bot: Bot) -> tuple[int | None, int, str]:
        method = getattr(bot, 'get_my_star_balance', None)
        if method is None:
            return None, 0, ''
        try:
            balance = await method(request_timeout=8)
        except Exception as exc:
            return None, 0, f'Stars API: {type(exc).__name__}'
        amount = getattr(balance, 'amount', None)
        if amount is None or isinstance(amount, bool):
            return None, 0, 'Stars API вернул некорректный баланс'
        return int(amount), int(getattr(balance, 'nanostar_amount', 0) or 0), ''

    async def connect_receiver(
        self,
        token: str,
        *,
        actor_id: int,
        confirm_foreign_webhook: bool = False,
        display_name: str = '',
    ) -> dict:
        """Validate, encrypt, store in reserve, and configure webhook for a new receiver bot."""
        cleaned = (token or '').strip()
        try:
            bot_id = extract_bot_id(cleaned)
        except ValueError as exc:
            raise StarsReceiverError(str(exc)) from None
        vault = self._vault()
        if self._main_bot_id is not None and bot_id == self._main_bot_id:
            raise StarsReceiverError('Нельзя подключить основной бот магазина как отдельную кассу.')
        existing = await self.get_receiver(bot_id)
        if existing:
            raise StarsReceiverError(
                f"Касса @{existing['username']} (ID {bot_id}) уже добавлена. Используй «Заменить токен» в её карточке."
            )

        probe_bot = self._make_bot(cleaned)
        keep_bot = False
        try:
            try:
                me = await probe_bot.get_me(request_timeout=8)
            except Exception as exc:
                safe = redact_secrets(f'{type(exc).__name__}: {exc}', cleaned)
                raise StarsReceiverError(f'Telegram отклонил токен или не ответил ({safe[:120]}).') from None
            if not getattr(me, 'is_bot', True) or int(me.id) != bot_id:
                raise StarsReceiverError('Ответ getMe не соответствует ID токена.')
            if self._main_bot_id is not None and int(me.id) == self._main_bot_id:
                raise StarsReceiverError('Нельзя подключить основной бот магазина как отдельную кассу.')
            username = (getattr(me, 'username', '') or f'bot_{bot_id}').lstrip('@')
            encrypted = vault.encrypt(cleaned)
            secret = generate_webhook_secret()
            stamp = now()
            await self.db.execute(
                """INSERT INTO stars_receivers(
                       bot_id, username, display_name, token_encrypted, webhook_secret,
                       status, configured, rr_enabled, daily_cap_stars, daily_cap_count, daily_cap_mode,
                       balance_stars, balance_nanos, last_error, created_at
                   ) VALUES(?,?,?,?,?,'reserve',0,1,0,0,'issued',NULL,0,'setting_up',?)""",
                (bot_id, username, (display_name or '').strip()[:60], encrypted, secret, stamp),
            )
            await self.db.execute(
                'INSERT OR IGNORE INTO stars_sync_state(bot_id, ledger_offset, history_complete) VALUES(?,0,0)',
                (bot_id,),
            )

            bal_stars, bal_nanos, stars_warn = await self._check_stars_api(probe_bot)
            if bal_stars is not None:
                await self.db.execute(
                    'UPDATE stars_receivers SET balance_stars=?, balance_nanos=? WHERE bot_id=?',
                    (bal_stars, bal_nanos, bot_id),
                )
                await self.db.execute(
                    'UPDATE stars_sync_state SET balance_stars=?, balance_nanos=? WHERE bot_id=?',
                    (bal_stars, bal_nanos, bot_id),
                )

            try:
                await self._check_and_install_webhook(
                    probe_bot, bot_id, secret, confirm_foreign_webhook=confirm_foreign_webhook,
                )
            except ForeignWebhookError:
                await self.db.execute(
                    "UPDATE stars_receivers SET configured=0, last_error='foreign_webhook' WHERE bot_id=?",
                    (bot_id,),
                )
                await self.db.audit(actor_id, 'stars_receiver_pending_webhook', f'{bot_id}:@{username}')
                raise
            except StarsReceiverError as exc:
                safe_err = redact_secrets(str(exc), cleaned, secret)[:250]
                await self.db.execute(
                    'UPDATE stars_receivers SET configured=0, last_error=? WHERE bot_id=?',
                    (safe_err, bot_id),
                )
                await self.db.audit(actor_id, 'stars_receiver_config_error', f'{bot_id}:@{username}')
                raise

            await self.db.execute(
                'UPDATE stars_receivers SET configured=1, last_error=? WHERE bot_id=?',
                (stars_warn[:250], bot_id),
            )
            await self._evict_bot(bot_id)
            self._bots[bot_id] = probe_bot
            keep_bot = True
            await self.db.audit(actor_id, 'stars_receiver_added', f'{bot_id}:@{username}')
            return await self.get_receiver(bot_id)
        finally:
            if not keep_bot:
                await _safe_close_bot(probe_bot)

    async def retry_webhook(
        self,
        bot_id: int,
        *,
        actor_id: int,
        confirm_foreign_webhook: bool = False,
    ) -> dict:
        """Retry webhook installation for a stored receiver using its encrypted token."""
        row = await self.get_receiver(bot_id)
        if not row:
            raise StarsReceiverError('Касса не найдена.')
        bot = await self.get_bot(bot_id)
        try:
            await self._check_and_install_webhook(
                bot, bot_id, row['webhook_secret'], confirm_foreign_webhook=confirm_foreign_webhook,
            )
        except ForeignWebhookError:
            await self.db.execute(
                "UPDATE stars_receivers SET configured=0, last_error='foreign_webhook' WHERE bot_id=?",
                (bot_id,),
            )
            raise
        except StarsReceiverError as exc:
            safe_err = redact_secrets(str(exc), row['webhook_secret'])[:250]
            await self.db.execute(
                'UPDATE stars_receivers SET configured=0, last_error=? WHERE bot_id=?',
                (safe_err, bot_id),
            )
            raise
        await self.db.execute(
            "UPDATE stars_receivers SET configured=1, last_error='' WHERE bot_id=?",
            (bot_id,),
        )
        await self.db.audit(actor_id, 'stars_receiver_webhook_updated', f"{bot_id}:@{row['username']}")
        return await self.get_receiver(bot_id)

    async def replace_token(
        self,
        bot_id: int,
        new_token: str,
        *,
        actor_id: int,
        confirm_foreign_webhook: bool = False,
    ) -> dict:
        """Replace token strictly for the same Telegram bot ID and re-verify its webhook."""
        row = await self.get_receiver(bot_id)
        if not row:
            raise StarsReceiverError('Касса не найдена.')
        cleaned = (new_token or '').strip()
        try:
            token_bot_id = extract_bot_id(cleaned)
        except ValueError as exc:
            raise StarsReceiverError(str(exc)) from None
        if token_bot_id != bot_id:
            raise StarsReceiverError(
                f'Токен принадлежит другому боту (ID {token_bot_id}). Разрешена замена только для ID {bot_id}.'
            )
        vault = self._vault()
        probe_bot = self._make_bot(cleaned)
        keep_bot = False
        try:
            try:
                me = await probe_bot.get_me(request_timeout=8)
            except Exception as exc:
                safe = redact_secrets(f'{type(exc).__name__}: {exc}', cleaned)
                raise StarsReceiverError(f'Telegram отклонил новый токен ({safe[:120]}).') from None
            if int(me.id) != bot_id:
                raise StarsReceiverError(
                    f'Токен вернул другой bot ID ({me.id} вместо {bot_id}). Подмена кассы запрещена.'
                )
            username = (getattr(me, 'username', '') or row['username']).lstrip('@')
            new_secret = generate_webhook_secret()
            await self._check_and_install_webhook(
                probe_bot, bot_id, new_secret, confirm_foreign_webhook=confirm_foreign_webhook,
            )
            encrypted = vault.encrypt(cleaned)
            await self.db.execute(
                """UPDATE stars_receivers
                   SET username=?, token_encrypted=?, webhook_secret=?, configured=1, last_error=''
                   WHERE bot_id=?""",
                (username, encrypted, new_secret, bot_id),
            )
            async with self._bot_lock(bot_id):
                await self._evict_bot(bot_id)
                self._bots[bot_id] = probe_bot
                keep_bot = True
            await self.db.audit(actor_id, 'stars_receiver_token_replaced', f'{bot_id}:@{username}')
            return await self.get_receiver(bot_id)
        finally:
            if not keep_bot:
                await _safe_close_bot(probe_bot)

    async def register_from_env(self) -> list[int]:
        """Optionally register receiver tokens from STARS_BOT_TOKENS into reserve without activating."""
        if not self.config.stars_bot_tokens:
            return []
        added: list[int] = []
        for token in self.config.stars_bot_tokens:
            try:
                bot_id = extract_bot_id(token)
            except ValueError:
                log.warning('Skipping malformed token entry in STARS_BOT_TOKENS')
                continue
            if await self.get_receiver(bot_id):
                continue
            try:
                await self.connect_receiver(token, actor_id=0)
                added.append(bot_id)
                log.info('Registered Stars receiver bot_id=%s in reserve from env', bot_id)
            except StarsReceiverError as exc:
                log.warning('Could not register STARS_BOT_TOKENS entry %s: %s', bot_id, redact_secrets(exc, token))
        return added

    async def set_status(self, bot_id: int, status: str, *, actor_id: int) -> tuple[dict, bool]:
        """Change receiver status. Return (updated_row, switched_routing_from_main)."""
        if status not in RECEIVER_STATUSES:
            raise StarsReceiverError('Недопустимый статус кассы.')
        row = await self.get_receiver(bot_id)
        if not row:
            raise StarsReceiverError('Касса не найдена.')
        if status == 'active':
            if not row['configured']:
                raise StarsReceiverError('Касса не настроена (проверь webhook). Сначала заверши настройку.')
            vault = self._vault()
            try:
                vault.decrypt(row['token_encrypted'])
            except VaultDecryptError as exc:
                raise StarsReceiverError(str(exc)) from None

        def txn(con):
            con.execute('UPDATE stars_receivers SET status=? WHERE bot_id=?', (status, bot_id))
            switched = False
            if not con.execute("SELECT 1 FROM stars_receivers WHERE status!='archived' LIMIT 1").fetchone():
                con.execute("INSERT INTO settings(key,value) VALUES('stars_routing_mode','main') ON CONFLICT(key) DO UPDATE SET value='main'")
            if status == 'active':
                mode_row = con.execute("SELECT value FROM settings WHERE key='stars_routing_mode'").fetchone()
                current_mode = (mode_row['value'] if mode_row else '') or 'main'
                if current_mode == 'main':
                    con.execute(
                        "INSERT INTO settings(key,value) VALUES('stars_routing_mode','single') "
                        'ON CONFLICT(key) DO UPDATE SET value=excluded.value'
                    )
                    con.execute(
                        "INSERT INTO settings(key,value) VALUES('stars_selected_bot_id',?) "
                        'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                        (str(bot_id),),
                    )
                    switched = True
            con.execute(
                'INSERT INTO audit(actor,action,subject,created_at) VALUES(?,?,?,?)',
                (actor_id, 'stars_receiver_status', f"{bot_id}:{row['status']}->{status}", now()),
            )
            return switched

        switched = await self.db.atomic(txn)
        return await self.get_receiver(bot_id), switched

    async def activate_ready_receivers(self, *, actor_id: int) -> tuple[list[int], str]:
        """Activate all configured reserve receivers and switch off main mode if needed."""
        candidates = [
            r for r in await self.list_receivers(include_archived=False)
            if r['configured'] and r['status'] == 'reserve'
        ]
        if not candidates:
            return [], ''
        vault = self._vault()
        valid_ids: list[int] = []
        for rec in candidates:
            try:
                vault.decrypt(rec['token_encrypted'])
            except VaultDecryptError:
                continue
            valid_ids.append(int(rec['bot_id']))
        if not valid_ids:
            return [], ''

        def txn(con):
            stamp = now()
            for bid in valid_ids:
                con.execute("UPDATE stars_receivers SET status='active' WHERE bot_id=? AND status='reserve' AND configured=1", (bid,))
                con.execute(
                    'INSERT INTO audit(actor,action,subject,created_at) VALUES(?,?,?,?)',
                    (actor_id, 'stars_receiver_status', f'{bid}:reserve->active', stamp),
                )
            active_rows = con.execute(
                "SELECT bot_id FROM stars_receivers WHERE status='active' AND configured=1 ORDER BY created_at ASC, bot_id ASC"
            ).fetchall()
            mode_row = con.execute("SELECT value FROM settings WHERE key='stars_routing_mode'").fetchone()
            current_mode = (mode_row['value'] if mode_row else '') or 'main'
            new_mode = ''
            if current_mode == 'main' and active_rows:
                if len(active_rows) == 1:
                    new_mode = 'single'
                    con.execute(
                        "INSERT INTO settings(key,value) VALUES('stars_selected_bot_id',?) "
                        'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                        (str(active_rows[0]['bot_id']),),
                    )
                else:
                    new_mode = 'round_robin'
                con.execute(
                    "INSERT INTO settings(key,value) VALUES('stars_routing_mode',?) "
                    'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                    (new_mode,),
                )
                con.execute(
                    'INSERT INTO audit(actor,action,subject,created_at) VALUES(?,?,?,?)',
                    (actor_id, 'stars_routing_updated', f'auto:{new_mode}', stamp),
                )
            return new_mode

        switched_mode = await self.db.atomic(txn)
        return valid_ids, switched_mode

    async def set_routing_mode(
        self,
        mode: str,
        *,
        actor_id: int,
        selected_bot_id: int | None = None,
    ) -> None:
        if mode not in ROUTING_MODES:
            raise StarsReceiverError('Неизвестный режим приёма платежей.')
        if mode == 'single' and selected_bot_id is not None and selected_bot_id > 0:
            row = await self.get_receiver(selected_bot_id)
            if not row or not row['configured'] or row['status'] != 'active':
                raise StarsReceiverError('Выбранная касса должна быть активной и настроенной.')

        def txn(con):
            if mode == 'main' and con.execute("SELECT 1 FROM stars_receivers WHERE status!='archived' LIMIT 1").fetchone():
                raise StarsReceiverError('Основной бот принимает Stars только когда нет подключённых касс.')
            con.execute(
                "INSERT INTO settings(key,value) VALUES('stars_routing_mode',?) "
                'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (mode,),
            )
            if selected_bot_id is not None:
                con.execute(
                    "INSERT INTO settings(key,value) VALUES('stars_selected_bot_id',?) "
                    'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                    (str(selected_bot_id),),
                )
            subject = f'{mode}:{selected_bot_id}' if selected_bot_id is not None else mode
            con.execute(
                'INSERT INTO audit(actor,action,subject,created_at) VALUES(?,?,?,?)',
                (actor_id, 'stars_routing_updated', subject, now()),
            )

        await self.db.atomic(txn)

    async def set_allow_main_fallback(self, allow: bool, *, actor_id: int) -> None:
        # Deprecated setting retained for compatibility with old callback buttons.
        if allow and await self.db.read("SELECT 1 FROM stars_receivers WHERE status!='archived' LIMIT 1"):
            raise StarsReceiverError('При подключённых кассах автооткат на основной бот запрещён.')
        await self.db.set_setting('stars_allow_main_fallback', '0')
        await self.db.audit(actor_id, 'stars_routing_updated', 'main_fallback=automatic_when_unlinked')

    async def set_daily_cap(
        self,
        bot_id: int,
        *,
        actor_id: int,
        cap_stars: int | None = None,
        cap_count: int | None = None,
        cap_mode: str | None = None,
    ) -> dict:
        row = await self.get_receiver(bot_id)
        if not row:
            raise StarsReceiverError('Касса не найдена.')
        new_stars = row['daily_cap_stars'] if cap_stars is None else int(cap_stars)
        new_count = row['daily_cap_count'] if cap_count is None else int(cap_count)
        new_mode = row['daily_cap_mode'] if cap_mode is None else cap_mode
        if new_stars < 0 or new_stars > 100_000_000:
            raise StarsReceiverError('Лимит Stars должен быть от 0 до 100 000 000.')
        if new_count < 0 or new_count > 1_000_000:
            raise StarsReceiverError('Лимит числа счетов должен быть от 0 до 1 000 000.')
        if new_mode not in ('issued', 'paid'):
            raise StarsReceiverError('Некорректный режим учёта лимита.')
        await self.db.execute(
            'UPDATE stars_receivers SET daily_cap_stars=?, daily_cap_count=?, daily_cap_mode=? WHERE bot_id=?',
            (new_stars, new_count, new_mode, bot_id),
        )
        await self.db.audit(
            actor_id,
            'stars_receiver_cap',
            f'{bot_id}:{new_stars}⭐:{new_count}cnt:{new_mode}',
        )
        return await self.get_receiver(bot_id)

    async def set_display_name(self, bot_id: int, name: str, *, actor_id: int) -> dict:
        row = await self.get_receiver(bot_id)
        if not row:
            raise StarsReceiverError('Касса не найдена.')
        cleaned = (name or '').strip()[:60]
        await self.db.execute('UPDATE stars_receivers SET display_name=? WHERE bot_id=?', (cleaned, bot_id))
        await self.db.audit(actor_id, 'stars_receiver_renamed', f'{bot_id}:{cleaned[:40]}')
        return await self.get_receiver(bot_id)

    async def set_rr_enabled(self, bot_id: int, enabled: bool, *, actor_id: int) -> dict:
        row = await self.get_receiver(bot_id)
        if not row:
            raise StarsReceiverError('Касса не найдена.')
        await self.db.execute('UPDATE stars_receivers SET rr_enabled=? WHERE bot_id=?', (int(bool(enabled)), bot_id))
        await self.db.audit(actor_id, 'stars_receiver_rr', f'{bot_id}:{int(bool(enabled))}')
        return await self.get_receiver(bot_id)

    async def diagnostics(self, bot_id: int) -> dict:
        """Run safe live API and webhook checks for a receiver without revealing secrets."""
        row = await self.get_receiver(bot_id)
        if not row:
            raise StarsReceiverError('Касса не найдена.')
        result = {
            'bot_id': bot_id,
            'username': row['username'],
            'status': row['status'],
            'configured': bool(row['configured']),
            'vault_ok': False,
            'me_ok': False,
            'webhook_ok': False,
            'webhook_url': '',
            'webhook_pending': 0,
            'webhook_error': '',
            'webhook_allowed': [],
            'webhook_updates_ok': False,
            'public_health_ok': None,
            'public_health_note': '',
            'stars_api_ok': False,
            'balance_stars': row['balance_stars'],
            'response_ms': None,
            'open_orders': 0,
            'paid_orders': 0,
            'last_error': row['last_error'],
        }
        counts = await self.db.read(
            """SELECT
                   COUNT(CASE WHEN status='pending' THEN 1 END) AS open_n,
                   COUNT(CASE WHEN status='paid' THEN 1 END) AS paid_n
               FROM orders WHERE provider='stars' AND payment_bot_id=?""",
            (bot_id,),
        ) or {}
        result['open_orders'] = int(counts.get('open_n') or 0)
        result['paid_orders'] = int(counts.get('paid_n') or 0)

        try:
            bot = await self.get_bot(bot_id)
            result['vault_ok'] = True
        except StarsReceiverError as exc:
            result['last_error'] = redact_secrets(exc)[:200]
            return result

        started = monotonic()
        try:
            me = await bot.get_me(request_timeout=8)
            result['me_ok'] = int(me.id) == bot_id
            result['username'] = (getattr(me, 'username', '') or row['username']).lstrip('@')
        except Exception as exc:
            result['last_error'] = redact_secrets(f'getMe: {type(exc).__name__}')

        try:
            info = await bot.get_webhook_info(request_timeout=8)
            expected = (
                receiver_webhook_url(self.config.public_base_url, bot_id)
                if self.config.public_https_configured else ''
            )
            url = (getattr(info, 'url', '') or '').strip()
            result['webhook_url'] = url
            result['webhook_pending'] = int(getattr(info, 'pending_update_count', 0) or 0)
            result['webhook_error'] = redact_secrets(getattr(info, 'last_error_message', '') or '')[:200]
            allowed = list(getattr(info, 'allowed_updates', None) or [])
            result['webhook_allowed'] = allowed
            updates_ok = not allowed or all(u in allowed for u in STARS_ALLOWED_UPDATES)
            result['webhook_updates_ok'] = updates_ok
            result['webhook_ok'] = bool(expected and url == expected and updates_ok)
        except Exception as exc:
            result['webhook_error'] = redact_secrets(f'getWebhookInfo: {type(exc).__name__}')

        health_ok, health_note = await self.probe_public_health()
        result['public_health_ok'] = health_ok
        result['public_health_note'] = health_note

        bal, _, warn = await self._check_stars_api(bot)
        if bal is not None:
            result['stars_api_ok'] = True
            result['balance_stars'] = bal
        elif warn:
            result['last_error'] = result['last_error'] or warn
        result['response_ms'] = max(0, int((monotonic() - started) * 1000))
        return result

    async def _record_anomaly(self, bot_id: int, update_id: int, kind: str, order_id: str,
                              user_id: int | None, amount: int | None, reason: str,
                              main_bot: Bot | None, config: Config | None) -> None:
        safe_reason = redact_secrets(reason)[:250]
        await self.db.execute(
            """INSERT OR IGNORE INTO stars_payment_anomalies(
                   bot_id, update_id, kind, order_id, user_id, amount, reason, created_at
               ) VALUES(?,?,?,?,?,?,?,?)""",
            (bot_id, update_id, kind, (order_id or '')[:64], user_id, amount, safe_reason, now()),
        )
        if main_bot is not None and config is not None:
            rec = await self.get_receiver(bot_id)
            label = f"@{rec['username']}" if rec else str(bot_id)
            text = (
                f"⚠️ <b>Аномалия платежа Stars</b>\n\n"
                f"Касса: <b>{escape(label)}</b> (<code>{bot_id}</code>)\n"
                f"Заказ: <code>{escape((order_id or '—')[:64])}</code>\n"
                f"Пользователь: <code>{user_id or '—'}</code> · Сумма: <b>{amount or '—'} ⭐</b>\n"
                f"Причина: {escape(safe_reason)}"
            )
            for admin_id in config.admin_ids:
                await safe_send(main_bot, admin_id, text)

    async def _claim_update(self, bot_id: int, update_id: int, kind: str) -> str:
        """Atomically claim (bot_id, update_id). Return 'claimed', 'done', or 'busy'."""
        stamp = now()
        stale_before = in_seconds(-_PROCESSING_STALE_SECONDS)

        def txn(con):
            row = con.execute(
                'SELECT state, created_at FROM stars_incoming_updates WHERE bot_id=? AND update_id=?',
                (bot_id, update_id),
            ).fetchone()
            if row:
                if row['state'] == 'done':
                    return 'done'
                if row['created_at'] > stale_before:
                    return 'busy'
                con.execute(
                    "UPDATE stars_incoming_updates SET state='processing', kind=?, created_at=? "
                    'WHERE bot_id=? AND update_id=?',
                    (kind, stamp, bot_id, update_id),
                )
                return 'claimed'
            con.execute(
                "INSERT INTO stars_incoming_updates(bot_id, update_id, kind, state, created_at) "
                "VALUES(?,?,?,'processing',?)",
                (bot_id, update_id, kind, stamp),
            )
            return 'claimed'

        return await self.db.atomic(txn)

    async def _finish_update(self, bot_id: int, update_id: int) -> None:
        await self.db.execute(
            "UPDATE stars_incoming_updates SET state='done', processed_at=? WHERE bot_id=? AND update_id=?",
            (now(), bot_id, update_id),
        )

    async def _release_update(self, bot_id: int, update_id: int) -> None:
        await self.db.execute(
            "DELETE FROM stars_incoming_updates WHERE bot_id=? AND update_id=? AND state='processing'",
            (bot_id, update_id),
        )

    def _schedule_bg(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _handle_service_message(
        self,
        bot_id: int,
        receiver_bot: Bot,
        message,
        *,
        main_bot: Bot | None,
        config: Config | None,
    ) -> None:
        """Minimal service interface for receiver bots: /start, /paysupport, /terms, /cancel."""
        from .handlers_user import deliver_support_ticket

        chat = getattr(message, 'chat', None)
        user = getattr(message, 'from_user', None)
        text = (getattr(message, 'text', None) or '').strip()
        if not chat or getattr(chat, 'type', '') != 'private' or not user or not text:
            return

        key = (bot_id, int(user.id))
        now_mono = monotonic()
        if len(self._support_prompts) > 200:
            expired_keys = [k for k, exp in self._support_prompts.items() if exp <= now_mono]
            for ek in expired_keys:
                self._support_prompts.pop(ek, None)
        command = text.split(maxsplit=1)[0].split('@')[0].lower()
        project_name = await self.db.project_name()

        if command == '/cancel':
            self._support_prompts.pop(key, None)
            await receiver_bot.send_message(user.id, 'Действие отменено.', request_timeout=5)
            return
        if command == '/terms':
            self._support_prompts.pop(key, None)
            terms = get_terms_of_service(project_name, help_label=None)
            await receiver_bot.send_message(user.id, terms[:4000], request_timeout=5)
            return
        if command == '/paysupport':
            self._support_prompts[key] = monotonic() + _SUPPORT_STATE_TTL
            await receiver_bot.send_message(
                user.id,
                '🛟 Опиши вопрос по оплате одним сообщением. Мы передадим его в поддержку магазина. '
                'Чтобы отменить, отправь /cancel.',
                request_timeout=5,
            )
            return
        if command == '/start':
            self._support_prompts.pop(key, None)
            note = (
                f'⭐ Это служебный бот оплаты <b>{escape(project_name)}</b>.\n\n'
                'Все покупки, каталог и выдача доступа находятся в основном боте.\n'
                'По вопросам оплаты: /paysupport\n'
                'Условия сервиса: /terms'
            )
            markup = None
            if self._main_username:
                from .ui import link
                markup = kb((link('Перейти в основной бот', f'https://t.me/{self._main_username}'),))
            await receiver_bot.send_message(user.id, note, reply_markup=markup, request_timeout=5)
            return

        # Handle /paysupport reply body if user was prompted.
        expires = self._support_prompts.get(key, 0.0)
        if expires > monotonic() and not text.startswith('/'):
            if len(text.encode('utf-16-le')) // 2 > 3000:
                await receiver_bot.send_message(
                    user.id, 'Пришли текст обращения до 3000 символов.', request_timeout=5,
                )
                return
            self._support_prompts.pop(key, None)
            username = getattr(user, 'username', None) or ''
            name = getattr(user, 'full_name', None) or str(user.id)

            def save(con):
                return con.execute(
                    """INSERT INTO payment_support_tickets(user_id, name, username, body, created_at, source_bot_id)
                       VALUES(?,?,?,?,?,?)""",
                    (int(user.id), name, username, text, now(), bot_id),
                ).lastrowid

            ticket_id = await self.db.atomic(save)
            delivered = False
            if main_bot is not None and config is not None:
                delivered = await deliver_support_ticket(main_bot, self.db, config, ticket_id)
            reply = (
                f'Обращение №{ticket_id} отправлено администратору.'
                if delivered else
                f'Обращение №{ticket_id} сохранено. Администратор получит его в ближайшее время.'
            )
            await receiver_bot.send_message(user.id, reply, request_timeout=5)

    async def process_update(
        self,
        bot_id: int,
        payload: dict,
        *,
        main_bot: Bot | None,
        shop: Shop,
        access=None,
        config: Config | None = None,
    ) -> str:
        """Validate and process one Telegram Update scoped strictly to receiver bot_id."""
        from .handlers_user import (
            _finalize_paid_tariff,
            process_stars_pre_checkout,
            process_stars_successful_payment,
        )

        if not isinstance(payload, dict):
            raise InvalidUpdate('Payload must be a JSON object.')
        try:
            update = Update.model_validate(payload)
        except ValidationError:
            raise InvalidUpdate('Invalid Telegram Update payload.') from None

        receiver_bot = await self.get_bot(bot_id)

        if update.pre_checkout_query is not None:
            # Answer pre_checkout_query fast without adding a write lock ahead of the 10s deadline.
            try:
                await process_stars_pre_checkout(
                    update.pre_checkout_query,
                    shop,
                    main_bot,
                    payment_bot_id=bot_id,
                    answer_bot=receiver_bot,
                    config=config,
                )
            except (sqlite3.Error, OSError) as exc:
                raise RetryablePaymentError(type(exc).__name__) from None
            return 'pre_checkout_query'

        message = update.message
        if message is None:
            return 'ignored'

        update_id = int(update.update_id)
        async with self._update_lock(bot_id, update_id):
            if message.successful_payment is not None:
                claim = await self._claim_update(bot_id, update_id, 'successful_payment')
                if claim in ('done', 'busy'):
                    return f'duplicate:{claim}'
                payment = message.successful_payment
                try:
                    changed, mismatch = await process_stars_successful_payment(
                        payment,
                        message.from_user.id,
                        message.date,
                        shop,
                        payment_bot_id=bot_id,
                    )
                except (sqlite3.Error, OSError) as exc:
                    await self._release_update(bot_id, update_id)
                    raise RetryablePaymentError(type(exc).__name__) from None
                except Exception as exc:
                    await self._release_update(bot_id, update_id)
                    log.exception('Unexpected failure processing successful_payment on bot %s', bot_id)
                    raise RetryablePaymentError(type(exc).__name__) from None

                if mismatch is not None:
                    await self._record_anomaly(
                        bot_id,
                        update_id,
                        'mismatch',
                        payment.invoice_payload,
                        message.from_user.id,
                        payment.total_amount,
                        mismatch,
                        main_bot,
                        config,
                    )
                    await self._finish_update(bot_id, update_id)
                    try:
                        await receiver_bot.send_message(
                            message.from_user.id,
                            'Сохрани чек и напиши в /paysupport для сверки платежа.',
                            request_timeout=5,
                        )
                    except (TelegramAPIError, OSError, TimeoutError):
                        pass
                    return 'mismatch'

                await self._finish_update(bot_id, update_id)
                if changed:
                    order_id = payment.invoice_payload
                    async def deliver():
                        delivered = False
                        if main_bot is not None:
                            try:
                                delivered = await _finalize_paid_tariff(main_bot, shop, config, access, order_id)
                            except Exception:
                                log.warning('Background delivery deferred for order %s', order_id, exc_info=True)
                        if not delivered and main_bot is not None:
                            order = await shop.order(order_id)
                            if order and order['channels'] == '[]' and order['delivery_urls'] == '[]':
                                await safe_send(
                                    main_bot,
                                    message.from_user.id,
                                    '✅ <b>Покупка подтверждена!</b> Товар добавлен в «🧾 Мои покупки».',
                                )
                            else:
                                await safe_send(
                                    main_bot,
                                    message.from_user.id,
                                    '✅ <b>Оплата подтверждена</b>\n\n'
                                    'Готовим ссылку на вход. Она появится здесь и в разделе «Мои доступы».',
                                )

                    self._schedule_bg(deliver())
                return 'successful_payment'

            if message.refunded_payment is not None:
                claim = await self._claim_update(bot_id, update_id, 'refunded_payment')
                if claim in ('done', 'busy'):
                    return f'duplicate:{claim}'
                payment = message.refunded_payment
                try:
                    if payment.currency == 'XTR':
                        await shop.refund_stars(
                            payment.telegram_payment_charge_id,
                            payment.total_amount,
                            order_id=payment.invoice_payload,
                            payment_bot_id=bot_id,
                        )
                except (sqlite3.Error, OSError) as exc:
                    await self._release_update(bot_id, update_id)
                    raise RetryablePaymentError(type(exc).__name__) from None
                await self._finish_update(bot_id, update_id)
                return 'refunded_payment'

            # Non-payment private service commands (/start, /paysupport, /terms, /cancel).
            claim = await self._claim_update(bot_id, update_id, 'message')
            if claim in ('done', 'busy'):
                return f'duplicate:{claim}'
            try:
                await self._handle_service_message(
                    bot_id, receiver_bot, message, main_bot=main_bot, config=config,
                )
            except (sqlite3.Error, OSError) as exc:
                await self._release_update(bot_id, update_id)
                raise RetryablePaymentError(type(exc).__name__) from None
            except (TelegramAPIError, TimeoutError):
                log.info('Service message reply failed on receiver %s', bot_id)
            await self._finish_update(bot_id, update_id)
            return 'message'

    async def close(self) -> None:
        """Await in-flight background deliveries (bounded) and close every cached HTTP session."""
        if self._bg_tasks:
            tasks = list(self._bg_tasks)
            _, pending = await asyncio.wait(tasks, timeout=5.0)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        for bot_id in list(self._bots):
            await self._evict_bot(bot_id)
        self._support_prompts.clear()


def admin_receiver_label(row: dict | None, bot_id: int) -> str:
    if bot_id == 0:
        return 'Основной бот (исторический)'
    if not row:
        return f'Касса #{bot_id}'
    name = (row.get('display_name') or '').strip()
    username = f"@{row['username']}" if row.get('username') else f'ID {bot_id}'
    return f'{name} ({username})' if name else username


def unused_draft_notice_needed(order: dict | None, active_mode: str) -> bool:
    """Return True when an unsent main-bot Stars draft should not be reused after switching modes."""
    if not order or order.get('provider') != 'stars':
        return False
    return (
        int(order.get('payment_bot_id') or 0) == 0
        and active_mode != 'main'
        and not order.get('payment_url')
        and not order.get('invoice_sent_at')
        and not order.get('invoice_sending_at')
        and not order.get('checkout_id')
    )
