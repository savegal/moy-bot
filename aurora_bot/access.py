"""Reliable invitation provisioning, join-request authorization and expiry."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import html
import json
import logging
from time import monotonic
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary, ref as weak_ref
if TYPE_CHECKING:
    from aiogram import Bot

import aiohttp
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramEntityTooLarge, TelegramForbiddenError,
    TelegramNetworkError, TelegramRetryAfter, TelegramServerError,
)

from .alerts import paying_perk_rows
from .db import Database, in_seconds, now
from .service import Shop, ShopError, parse_date, RENEWAL_WINDOW_SECONDS, tariff_is_available
from .storefront import selected_layout, storefront_layout_for, storefront_scope
from .ui import cb, channel_entry_label, display_date, is_https_url, kb, link

log = logging.getLogger(__name__)


def invite_expiry(purchase_expiry: str | None) -> datetime:
    hard_limit = datetime.now(timezone.utc) + timedelta(days=6)
    end = parse_date(purchase_expiry)
    return min(hard_limit, end) if end else hard_limit


def delivery_card(order: dict, channels: list[dict], *, preview: bool = False):
    urls = json.loads(order['delivery_urls'])
    has_delivery = bool(urls or json.loads(order['channels']))
    is_admin = order['provider'] == 'admin'
    heading = 'Доступ открыт' if is_admin else 'Оплата подтверждена' if has_delivery else 'Покупка подтверждена'
    expiry = order['access_expires_at']
    term = f'Действует до · <b>{display_date(expiry)}</b>' if expiry else 'Срок доступа · <b>Навсегда</b>'
    text = f"✅ <b>{heading}</b>\n\n<b>{html.escape(order['title'])}</b>\n{term}"
    rows = [(link(f'🔗 Открыть канал {index}', url, style='success'),)
            for index, url in enumerate(urls, 1)]
    personal_channels = []
    for index, channel in enumerate(channels, len(rows) + 1):
        label = channel_entry_label(channel['channel_title'], fallback=f'🔗 Войти в канал {index}')
        if channel['invite_url'] and is_https_url(channel['invite_url']):
            rows.append((link(label, channel['invite_url'], style='success'),))
        elif preview:
            personal_channels.append(html.escape(channel['channel_title'][:60] or f'Канал {index}'))
    if personal_channels:
        text += '\n\nℹ️ Персональные приглашения появятся после оплаты:\n' + '\n'.join(
            f'• {name}' for name in personal_channels)
    if has_delivery or not is_admin:
        route, label = ('accesses', '🔓 Мои доступы') if has_delivery else ('my_orders', '🧾 Мои покупки')
        rows.append((cb(label, 'adm:deliverypreviewinfo' if preview else route,
                        style='primary' if not rows else None),))
    return text, rows


_CURRENT_CHANNEL_GRANT = """SELECT g.id FROM grants g JOIN purchases p ON p.id=g.purchase_id
    JOIN orders o ON o.id=p.order_id
    WHERE g.chat_id=? AND g.user_id=? AND g.superseded_at IS NULL AND g.state NOT IN ('expired','revoked')
      AND p.revoked_by_admin=0 AND (p.expires_at IS NULL OR p.expires_at>?)
      AND o.status='paid' AND o.refund_requested_at IS NULL"""


_CHANNEL_VALIDATION_CACHE: dict[int, tuple[weak_ref, dict[int, float]]] = {}
_CHANNEL_VALIDATION_TTL = 60.0


def _cached_channel_ok(bot: object, chat_id: int, now_mono: float) -> bool:
    entry = _CHANNEL_VALIDATION_CACHE.get(id(bot))
    if entry and entry[0]() is bot:
        return entry[1].get(chat_id, 0.0) > now_mono
    local = getattr(bot, '_aurora_channel_cache', None)
    return isinstance(local, dict) and local.get(chat_id, 0.0) > now_mono


def _mark_channel_ok(bot: object, chat_id: int, now_mono: float) -> None:
    key = id(bot)
    expiry = now_mono + _CHANNEL_VALIDATION_TTL
    entry = _CHANNEL_VALIDATION_CACHE.get(key)
    if entry and entry[0]() is bot:
        entry[1][chat_id] = expiry
        return
    try:
        bot_ref = weak_ref(bot, lambda _dead, k=key: _CHANNEL_VALIDATION_CACHE.pop(k, None))
    except TypeError:
        local = getattr(bot, '_aurora_channel_cache', None)
        if not isinstance(local, dict):
            local = {}
            try:
                setattr(bot, '_aurora_channel_cache', local)
            except AttributeError:
                return
        local[chat_id] = expiry
        return
    _CHANNEL_VALIDATION_CACHE[key] = (bot_ref, {chat_id: expiry})


def _forget_channel(bot: object, chat_id: int) -> None:
    entry = _CHANNEL_VALIDATION_CACHE.get(id(bot))
    if entry and entry[0]() is bot:
        entry[1].pop(chat_id, None)
    local = getattr(bot, '_aurora_channel_cache', None)
    if isinstance(local, dict):
        local.pop(chat_id, None)


async def validate_sale_channels(bot: Bot, channels: list[int], *, force: bool = False):
    if not channels:
        raise ShopError('К тарифу нужно привязать хотя бы один закрытый канал.')
    if force:
        for chat_id in channels:
            _forget_channel(bot, chat_id)
    now_mono = monotonic()
    pending = channels if force else [cid for cid in channels if not _cached_channel_ok(bot, cid, now_mono)]
    if not pending:
        return
    await _validate_sale_channels_uncached(bot, pending)


class ChannelCheckUnavailable(ShopError):
    """Temporary Telegram/network error while verifying a sale channel."""

    def __init__(self, message: str, *, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def is_transient_telegram_error(exc: BaseException) -> bool:
    """Return True for temporary Telegram/network/rate-limit errors."""
    if isinstance(exc, TelegramEntityTooLarge):
        return False
    return isinstance(
        exc,
        (TelegramRetryAfter, TelegramNetworkError, TelegramServerError, TimeoutError, aiohttp.ClientError, OSError),
    )


async def _validate_sale_channels_uncached(bot: Bot, channels: list[int]):
    async def validate(chat_id):
        try:
            chat, membership = await asyncio.gather(
                bot.get_chat(chat_id, request_timeout=6),
                bot.get_chat_member(chat_id, bot.id, request_timeout=6),
            )
        except Exception as exc:
            if is_transient_telegram_error(exc):
                if isinstance(exc, TelegramRetryAfter):
                    secs = max(1, int(getattr(exc, 'retry_after', 0) or 1))
                    raise ChannelCheckUnavailable(
                        f'Telegram временно ограничил проверку канала {chat_id} (повтор через {secs} с).',
                        retry_after=secs,
                    ) from exc
                raise ChannelCheckUnavailable(
                    f'Временно не удалось проверить канал {chat_id} из-за сбоя связи с Telegram. Повторите попытку.'
                ) from exc
            raise ShopError(f'Не удалось проверить канал {chat_id}. Проверьте ID и доступ бота.') from exc
        if chat.type not in ('channel', 'supergroup') or chat.username or chat.active_usernames:
            raise ShopError(f'{chat_id} должен быть закрытым каналом или закрытой супергруппой.')
        if not (membership.status == 'administrator' and membership.can_invite_users
                and membership.can_restrict_members):
            raise ShopError(f'В канале {chat_id} боту нужны права приглашения и исключения.')

    results = await asyncio.gather(*(validate(chat_id) for chat_id in channels), return_exceptions=True)
    first_transient: Exception | None = None
    for result in results:
        if isinstance(result, Exception):
            if not isinstance(result, ChannelCheckUnavailable):
                raise result
            if first_transient is None:
                first_transient = result
    if first_transient is not None:
        raise first_transient
    done_mono = monotonic()
    for chat_id in channels:
        _mark_channel_ok(bot, chat_id, done_mono)


async def resolve_join_request(request, result: str):
    query_id = getattr(request, 'query_id', None)
    if query_id:
        await request.bot.answer_chat_join_request_query(query_id, result, request_timeout=3)
    elif result == 'approve':
        await asyncio.wait_for(request.approve(), timeout=8)
    elif result == 'decline':
        await asyncio.wait_for(request.decline(), timeout=8)


class AccessManager:
    def __init__(self, db: Database, shop: Shop):
        self.db, self.shop = db, shop
        self.lock = shop.entitlement_lock
        self.provision_lock = asyncio.Lock()
        self.grant_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()

    def _grant_lock(self, grant_id: int) -> asyncio.Lock:
        lock = self.grant_locks.get(grant_id)
        if lock is None:
            lock = asyncio.Lock()
            self.grant_locks[grant_id] = lock
        return lock

    async def create_invite(self, bot: Bot, grant: dict, *, force: bool = False) -> bool:
        """Claim a row before network I/O, retry stale claims after restart."""
        def claim(con):
            row = con.execute('''SELECT g.*,p.expires_at FROM grants g JOIN purchases p ON g.purchase_id=p.id
                                JOIN orders o ON o.id=p.order_id
                                WHERE g.id=? AND g.superseded_at IS NULL AND p.revoked_by_admin=0
                                  AND o.status='paid' AND o.refund_requested_at IS NULL''', (grant['id'],)).fetchone()
            if not row or row['state'] in ('expired','revoked') or (row['state']=='joined' and not force):
                return None
            if row['expires_at'] and parse_date(row['expires_at']) <= datetime.now(timezone.utc):
                return None
            if invite_expiry(row['expires_at']) < datetime.now(timezone.utc) + timedelta(seconds=15):
                return None
            if row['state'] == 'ready' and not force and row['invite_expires_at'] and parse_date(row['invite_expires_at']) > datetime.now(timezone.utc):
                return None
            if row['state'] == 'creating' and row['processing_at'] and parse_date(row['processing_at']) > datetime.now(timezone.utc) - timedelta(minutes=2):
                return None
            con.execute("UPDATE grants SET state='creating', processing_at=? WHERE id=?", (now(),grant['id']))
            return dict(row)
        async with self._grant_lock(grant['id']):
            async with self.lock:
                row = await self.db.atomic(claim)
            if not row:
                return False
            expiry = invite_expiry(row['expires_at'])
            try:
                link = await asyncio.wait_for(bot.create_chat_invite_link(
                    chat_id=row['chat_id'],
                    name=f"Access {row['purchase_id']}-{row['user_id']}"[:32],
                    expire_date=expiry, creates_join_request=True), timeout=10)
                old = row['invite_url']
                def save_ready(con):
                    current_ts = now()
                    return con.execute(
                        '''UPDATE grants SET invite_url=?,invite_expires_at=?,state='ready',
                                             last_error='',processing_at=NULL
                           WHERE id=? AND state='creating' AND superseded_at IS NULL
                             AND EXISTS (SELECT 1 FROM purchases p JOIN orders o ON o.id=p.order_id
                                         WHERE p.id=grants.purchase_id
                                           AND (p.expires_at IS NULL OR p.expires_at>?)
                                           AND p.revoked_by_admin=0 AND o.status='paid' AND o.refund_requested_at IS NULL)''',
                        (link.invite_link, expiry.isoformat(timespec='seconds'), row['id'], current_ts),
                    ).rowcount
                async with self.lock:
                    saved = await self.db.atomic(save_ready)
                if not saved:
                    try:
                        await asyncio.wait_for(bot.revoke_chat_invite_link(row['chat_id'], link.invite_link), timeout=10)
                    except Exception:
                        log.info('Superseded invite cleanup failed for grant %s', row['id'])
                    return False
                if old and old != link.invite_link:
                    try:
                        await asyncio.wait_for(bot.revoke_chat_invite_link(row['chat_id'], old), timeout=10)
                    except Exception:
                        log.info('Old invite already revoked for grant %s', row['id'])
                return True
            except Exception as exc:
                log.warning('Invite failed for grant %s: %s', row['id'], exc)
                # A failed refresh must not invalidate the still-working previous link.
                state = row['state'] if (row['state'] in ('ready', 'joined') and row['invite_url']
                    and row['invite_expires_at'] and row['invite_expires_at'] > now()) else 'error'
                await self.db.execute("UPDATE grants SET state=?,last_error=?,processing_at=? WHERE id=? AND state='creating'",
                                      (state,str(exc)[:300],now(),row['id']))
                return False

    async def provision(self, bot: Bot, *, limit: int = 25):
        async with self.provision_lock:
            grants = await self.db.read("""SELECT g.* FROM grants g JOIN purchases p ON g.purchase_id=p.id
                JOIN orders o ON o.id=p.order_id
                WHERE g.superseded_at IS NULL AND p.revoked_by_admin=0 AND o.status='paid'
                  AND NOT EXISTS (SELECT 1 FROM grant_delivery_links l WHERE l.grant_id=g.id AND l.url IS NOT NULL)
                  AND (g.state='need_link' OR (g.state='ready' AND
                       (g.invite_expires_at IS NULL OR g.invite_expires_at<=?)) OR (g.state IN ('error','creating') AND
                       (g.processing_at IS NULL OR g.processing_at<?)))
                  AND (p.expires_at IS NULL OR p.expires_at>?) AND o.refund_requested_at IS NULL
                ORDER BY COALESCE(g.processing_at, ''), g.id LIMIT ?""",
                (now(), in_seconds(-120), in_seconds(15), limit), many=True)
            for grant in grants:
                await self.create_invite(bot, grant)

            eligible = """FROM orders o JOIN purchases p ON p.order_id=o.id
                WHERE o.status='paid' AND o.refund_requested_at IS NULL AND o.notice_sent=0
                  AND (o.notice_retry_at IS NULL OR o.notice_retry_at<=?)
                  AND (p.expires_at IS NULL OR p.expires_at>?)
                  AND (o.channels='[]' OR EXISTS (SELECT 1 FROM grants g WHERE g.purchase_id=p.id AND g.superseded_at IS NULL))
                  AND NOT EXISTS (SELECT 1 FROM grants g WHERE g.purchase_id=p.id AND g.superseded_at IS NULL AND
                    (g.state IN ('expired','revoked') OR (
                      NOT EXISTS (SELECT 1 FROM grant_delivery_links l WHERE l.grant_id=g.id AND l.url IS NOT NULL)
                      AND (g.state NOT IN ('ready','joined') OR (g.state='ready' AND
                           (g.invite_expires_at IS NULL OR g.invite_expires_at<=?))))))"""
            candidates = await self.db.read(f"""SELECT o.id {eligible}
                ORDER BY COALESCE(o.notice_retry_at,o.paid_at),o.id LIMIT ?""",
                (now(), now(), now(), limit), many=True)
            for candidate in candidates:
                async with self.shop.delivery_lock:
                    order = await self.db.read(f"""SELECT o.*,p.expires_at AS access_expires_at
                        {eligible} AND o.id=?""", (now(), now(), now(), candidate['id']))
                    if order:
                        await self.send_notice(bot, order)

    async def send_notice(self, bot: Bot, order: dict):
        try:
            grant_rows = await self.db.read(
                """SELECT COALESCE(l.url, g.invite_url) AS invite_url,
                          COALESCE(wc.title, '') AS channel_title
                   FROM grants g
                   JOIN purchases p ON p.id=g.purchase_id
                   LEFT JOIN grant_delivery_links l ON l.grant_id=g.id
                   LEFT JOIN welcome_channels wc ON wc.chat_id=g.chat_id
                   WHERE p.order_id=? AND g.superseded_at IS NULL AND g.state NOT IN ('expired','revoked')
                     AND NOT EXISTS (
                         SELECT 1 FROM tariff_channel_links t
                         WHERE t.tariff_id=p.tariff_id AND t.chat_id=g.chat_id AND t.retired_at IS NOT NULL
                     )
                     AND (l.url IS NOT NULL OR (g.state IN ('ready','joined') AND g.invite_url!=''))
                   ORDER BY g.id""",
                (order['id'],), many=True,
            )
            text, rows = delivery_card(order, grant_rows)
            if order['provider'] != 'admin':
                rows.extend(await paying_perk_rows(self.shop, self.db, order['user_id']))
            if rows:
                user_id = order['user_id']
                layout = storefront_layout_for(user_id) or await selected_layout(self.db)
                try:
                    with storefront_scope(layout, user_id):
                        await asyncio.wait_for(bot.send_message(user_id, text, reply_markup=kb(*rows)), timeout=10)
                except TypeError:
                    await asyncio.wait_for(bot.send_message(order['user_id'], text), timeout=10)
            else:
                await asyncio.wait_for(bot.send_message(order['user_id'], text), timeout=10)
        except Exception as exc:
            delay = max(300, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 300
            if isinstance(exc, TelegramForbiddenError):
                delay = 86400
            await self.db.execute('UPDATE orders SET notice_retry_at=? WHERE id=?',
                                  (in_seconds(delay), order['id']))
            log.warning('Delivery for order %s deferred: %s', order['id'], type(exc).__name__)
        else:
            await self.db.execute(
                'UPDATE orders SET notice_sent=1,notice_sent_at=COALESCE(notice_sent_at,?),notice_retry_at=NULL WHERE id=?',
                (now(), order['id']),
            )

    async def refresh_user(self, bot: Bot, user_id: int, grant_id: int) -> bool:
        grant = await self.db.read('SELECT g.*,p.expires_at FROM grants g JOIN purchases p ON p.id=g.purchase_id WHERE g.id=? AND g.user_id=?',
                                   (grant_id,user_id))
        if not grant or grant['state'] in ('revoked','expired'):
            return False
        if grant['expires_at'] and parse_date(grant['expires_at']) <= datetime.now(timezone.utc):
            return False
        return await self.create_invite(bot, grant, force=True)

    async def current_shared_invite(self, user_id: int, grant_id: int) -> str | None:
        row = await self.db.read("""SELECT l.url FROM grant_delivery_links l
            JOIN grants g ON g.id=l.grant_id JOIN purchases p ON p.id=g.purchase_id
            JOIN orders o ON o.id=p.order_id
            WHERE g.id=? AND g.user_id=? AND g.superseded_at IS NULL AND g.state NOT IN ('expired','revoked')
              AND p.revoked_by_admin=0 AND (p.expires_at IS NULL OR p.expires_at>?)
              AND o.status='paid' AND o.refund_requested_at IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM tariff_channel_links t
                  WHERE t.tariff_id=p.tariff_id AND t.chat_id=g.chat_id AND t.retired_at IS NOT NULL
              )""", (grant_id, user_id, now()))
        return row['url'] if row else None

    async def on_join_request(self, request, *, greet=None) -> str:
        """Authorize a join by active access to the requested chat."""
        chat_id, user_id = request.chat.id, request.from_user.id
        # Open channels never have a grant. Keep their traffic out of the
        # entitlement lock, which can be held during a Telegram API call.
        if not await self.db.paid_channel(chat_id):
            return 'unhandled'
        async with self.lock:
            grant = await self.db.read(
                _CURRENT_CHANNEL_GRANT + " ORDER BY (p.expires_at IS NULL) DESC, COALESCE(p.expires_at, '') DESC, g.id DESC LIMIT 1",
                (chat_id, user_id, now()),
            )
            if grant:
                # Keep approval serialized with refunds and access revocation.
                try:
                    await resolve_join_request(request, 'approve')
                except TelegramBadRequest as exc:
                    if 'USER_ALREADY_PARTICIPANT' not in (exc.message or '').upper():
                        raise
                await self.db.execute(
                    "UPDATE grants SET state='joined',joined_at=COALESCE(joined_at, ?) WHERE id=?",
                    (now(), grant['id']),
                )
                return 'approved'
        if not await self.db.paid_channel(chat_id):
            return 'unhandled'
        try:
            if greet:
                await greet()
        finally:
            # Closing the request ends Telegram's temporary messaging window.
            await resolve_join_request(request, 'decline')
        return 'denied'

    async def moved_purchase_for_request(self, request):
        chat_id = request.chat.id
        return await self.db.read("""SELECT p.id FROM purchases p JOIN orders o ON o.id=p.order_id
            WHERE p.user_id=?
              AND p.revoked_by_admin=0 AND (p.expires_at IS NULL OR p.expires_at>?)
              AND o.status='paid' AND o.refund_requested_at IS NULL
              AND (EXISTS (SELECT 1 FROM grants g WHERE g.purchase_id=p.id AND g.chat_id=?
                           AND g.superseded_at IS NOT NULL)
                OR EXISTS (SELECT 1 FROM tariff_channel_links t WHERE t.tariff_id=p.tariff_id AND t.chat_id=?
                           AND t.retired_at IS NOT NULL))
            ORDER BY p.id DESC LIMIT 1""", (request.from_user.id, now(), chat_id, chat_id))

    async def block_replaced_channel_entry(self, bot: Bot, chat_id: int, user_id: int, joined_at: datetime):
        timestamp = joined_at.astimezone(timezone.utc).isoformat(timespec='seconds')
        if not await self.db.read("""SELECT 1 FROM tariff_channel_links WHERE chat_id=? AND retired_at<=?
            UNION ALL SELECT 1 FROM grants WHERE chat_id=? AND user_id=? AND superseded_at<=? LIMIT 1""",
            (chat_id, timestamp, chat_id, user_id, timestamp)):
            return
        async with self.lock:
            if await self.db.read(_CURRENT_CHANNEL_GRANT + ' LIMIT 1', (chat_id, user_id, now())):
                return
            # A link without join requests can only be enforced once Telegram reports the entry.
            await bot.ban_chat_member(chat_id, user_id, until_date=datetime.now(timezone.utc) + timedelta(minutes=2),
                                      request_timeout=5)

    async def report_wrong_channel(self, bot: Bot, request, admins, *, approved: bool):
        chat_id, user_id = request.chat.id, request.from_user.id
        if not await self.db.paid_channel(chat_id):
            return
        requested_link = getattr(getattr(request, 'invite_link', None), 'invite_link', None)
        candidates = await self.db.read("""SELECT g.id, g.chat_id, p.title,
            COALESCE(l.url, g.invite_url) AS sent_url
            FROM grants g JOIN purchases p ON p.id=g.purchase_id JOIN orders o ON o.id=p.order_id
            LEFT JOIN grant_delivery_links l ON l.grant_id=g.id
            WHERE g.user_id=? AND o.status='paid' AND o.provider!='admin' AND o.refund_requested_at IS NULL
              AND p.revoked_by_admin=0 AND g.superseded_at IS NULL AND g.state NOT IN ('expired','revoked')
              AND (p.expires_at IS NULL OR p.expires_at>?) AND o.paid_at>=?
              AND COALESCE(l.url,g.invite_url)!=''
            ORDER BY o.paid_at DESC, g.id DESC""", (user_id, now(), in_seconds(-3600)), many=True)
        if requested_link and any(r['chat_id'] == chat_id and r['sent_url'] == requested_link for r in candidates):
            return
        wrong = [r for r in candidates if r['chat_id'] != chat_id]
        matches = [r for r in wrong if r['sent_url'] == requested_link]
        if not matches and (approved or len(wrong) != 1 or len(candidates) != 1):
            return
        row = (matches or wrong)[0]

        def claim(con):
            return con.execute("""INSERT OR IGNORE INTO access_link_reports(grant_id,observed_chat_id,created_at)
                VALUES(?,?,?) RETURNING id""", (row['id'], chat_id, now())).fetchone()

        report = await self.db.atomic(claim)
        if not report:
            return
        title = getattr(request.chat, 'title', None) or str(chat_id)
        name = getattr(request.from_user, 'full_name', None) or str(user_id)
        text = (f"⚠️ <b>Возможна ошибка в ссылке</b>\n\n"
                f"Покупатель · {html.escape(name)} (<code>{user_id}</code>)\n"
                f"Купил · {html.escape(row['title'])} (<code>{row['chat_id']}</code>)\n"
                f"Подал заявку · {html.escape(title)} (<code>{chat_id}</code>)")
        sent = False
        for admin_id in admins:
            try:
                await bot.send_message(admin_id, text, reply_markup=kb(
                    (cb('Прислать правильную ссылку', f"adm:fixlink:{report['id']}", style='primary'),),
                ), request_timeout=5)
                sent = True
            except (TelegramAPIError, TimeoutError):
                log.warning('Could not send link report %s to an administrator', report['id'])
        if not sent:
            await self.db.execute('DELETE FROM access_link_reports WHERE id=? AND corrected_at IS NULL', (report['id'],))

    async def notify_expiry(self, bot: Bot, *, before: bool):
        timestamp = now()
        phase = 'before' if before else 'after'
        when = 'p.expires_at>? AND p.expires_at<=?' if before else 'p.expires_at<=?'
        window = (timestamp, in_seconds(RENEWAL_WINDOW_SECONDS)) if before else (timestamp,)
        rows = await self.db.read(f"""SELECT p.id,p.user_id,p.tariff_id,p.title,p.expires_at
            FROM purchases p JOIN orders o ON o.id=p.order_id
            LEFT JOIN purchase_expiry_messages n ON n.purchase_id=p.id
            WHERE {when} AND o.status='paid' AND o.provider!='admin' AND o.duration_days>0
              AND o.refund_requested_at IS NULL AND p.revoked_by_admin=0
              AND n.{phase}_sent_at IS NULL AND COALESCE(n.{phase}_retry_at,'')<=?
              AND NOT EXISTS (
                SELECT 1 FROM purchases p2 JOIN orders o2 ON o2.id=p2.order_id
                WHERE p2.user_id=p.user_id AND p2.tariff_id=p.tariff_id AND p2.id!=p.id
                  AND p2.revoked_by_admin=0 AND o2.status='paid' AND o2.refund_requested_at IS NULL
                  AND (p2.expires_at IS NULL OR p2.expires_at>MAX(?,p.expires_at)))
              AND (? OR NOT EXISTS (
                SELECT 1 FROM grants g WHERE g.purchase_id=p.id AND g.state NOT IN ('expired','revoked')))
            ORDER BY p.expires_at,p.id LIMIT 25""", (*window, timestamp, timestamp, int(before)), many=True)
        for row in rows:
            claimed = await self.db.execute(f"""INSERT INTO purchase_expiry_messages(purchase_id,{phase}_retry_at)
                VALUES(?,?) ON CONFLICT(purchase_id) DO UPDATE SET {phase}_retry_at=excluded.{phase}_retry_at
                WHERE {phase}_sent_at IS NULL AND COALESCE({phase}_retry_at,'')<=?""",
                (row['id'], in_seconds(120), timestamp))
            if not claimed:
                continue
            if await self.shop.purchase_block(row['user_id'], row['tariff_id']):
                continue
            tariff = await self.shop.get_tariff(row['tariff_id'])
            renewal = tariff_is_available(tariff)
            if before and not renewal:
                continue
            title = html.escape(row['title'])
            text = (f'⏳ <b>Доступ заканчивается в течение часа</b>\n{title}' if before else
                    f'⏳ <b>Срок доступа закончился</b>\n{title}')
            markup = None
            if renewal:
                latest = html.escape(tariff['title'])
                text += f'\n\nПродли доступ к «{latest}» на действующих условиях.'
                markup = kb((cb('Продлить доступ', f"tariff:{row['tariff_id']}", style='success'),))
            try:
                user_id = row['user_id']
                with storefront_scope(await selected_layout(self.db), user_id):
                    await bot.send_message(user_id, text, reply_markup=markup, request_timeout=5)
            except TelegramForbiddenError:
                pass
            except (TelegramAPIError, TimeoutError):
                continue
            await self.db.execute(f'UPDATE purchase_expiry_messages SET {phase}_sent_at=? WHERE purchase_id=?',
                                  (now(), row['id']))

    async def revoke_expired(self, bot: Bot, *, limit: int = 50):
        """Remove expired members if no other active entitlement covers same channel."""
        grants = await self.db.read("""SELECT g.id FROM grants g JOIN purchases p ON p.id=g.purchase_id
            WHERE p.expires_at<=? AND g.state NOT IN ('expired','revoked')
              AND (g.revoke_retry_at IS NULL OR g.revoke_retry_at<=?)
            ORDER BY COALESCE(g.revoke_retry_at,p.expires_at),g.id LIMIT ?""", (now(), now(), limit), many=True)
        for grant in grants:
            await self.revoke_grant(bot, grant['id'])

    async def revoke_grant(self, bot: Bot, grant_id: int):
        async with self._grant_lock(grant_id):
            async def expired_grant():
                return await self.db.read("""SELECT g.* FROM grants g JOIN purchases p ON p.id=g.purchase_id
                    WHERE g.id=? AND p.expires_at<=? AND g.state NOT IN ('expired','revoked')""", (grant_id, now()))

            grant = await expired_grant()
            if not grant:
                return
            chat_id, user_id = grant['chat_id'], grant['user_id']

            async def has_other_access():
                return await self.db.read("""SELECT 1 FROM grants g JOIN purchases p ON p.id=g.purchase_id
                    JOIN orders o ON o.id=p.order_id
                    WHERE g.user_id=? AND g.chat_id=? AND g.id!=?
                      AND g.superseded_at IS NULL
                      AND p.revoked_by_admin=0 AND o.status='paid' AND o.refund_requested_at IS NULL
                      AND g.state NOT IN ('expired','revoked') AND (p.expires_at IS NULL OR p.expires_at>?) LIMIT 1""",
                    (user_id, chat_id, grant_id, now()))

            try:
                if not await has_other_access():
                    member = await asyncio.wait_for(bot.get_chat_member(chat_id, user_id), timeout=6)
                    async with self.lock:
                        if not await expired_grant():
                            return
                        if not await has_other_access():
                            if member.status in ('administrator', 'creator'):
                                raise ShopError('Участник имеет права администратора или владельца канала. '
                                                'Сначала снимите эту роль вручную, затем повторите отзыв.')
                            if member.status == 'member' or (member.status == 'restricted' and member.is_member):
                                # A temporary ban preserves moderator bans and permits a later repurchase.
                                until = datetime.now(timezone.utc) + timedelta(seconds=120)
                                await asyncio.wait_for(bot.ban_chat_member(chat_id, user_id, until_date=until), timeout=10)
            except Exception as exc:
                delay = max(120, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 120
                await self.db.execute('UPDATE grants SET revoke_retry_at=?,last_error=? WHERE id=?',
                                      (in_seconds(delay),str(exc)[:300],grant_id))
                log.warning('Member removal for grant %s failed: %s', grant_id, type(exc).__name__)
                return
            async with self.lock:
                if not await expired_grant():
                    return
                if grant['invite_url']:
                    try:
                        await asyncio.wait_for(bot.revoke_chat_invite_link(chat_id, grant['invite_url']), timeout=10)
                    except TelegramBadRequest:
                        pass
                    except Exception:
                        log.warning('Could not revoke invite for grant %s; join requests remain denied', grant_id)
                await self.db.execute(
                    """UPDATE grants SET state='expired',revoke_retry_at=NULL,unban_pending=0,last_error=''
                       WHERE id=? AND state NOT IN ('expired','revoked')""", (grant_id,),
                )
