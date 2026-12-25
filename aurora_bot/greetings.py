"""Discovery and delivery for welcome messages on Telegram join requests."""
from __future__ import annotations

import asyncio
from hashlib import sha256
import logging
from math import ceil
from time import monotonic, time
from uuid import uuid4

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramNotFound, TelegramRetryAfter
from aiogram.types import ChatJoinRequest, ChatMemberUpdated
from pydantic import ValidationError

from .access import resolve_join_request
from .db import Database, in_seconds, now
from .storefront import INLINE_LAYOUT, selected_layout, storefront_scope
from .ui import build_rich_post, cb, esc, kb, link, rendered_section, rich_media, rich_paragraphs, send_text

log = logging.getLogger(__name__)
WELCOME_CHAT_TYPES = ('channel', 'supergroup')
WELCOME_CATALOG_BUTTON = '🔞 Открыть фулл →'
WELCOME_SEND_WINDOW = 290  # Telegram allows 300 seconds. Leave room for request and clock delays.


async def _welcome_approval_allowed(db: Database, job: dict) -> bool:
    if await db.paid_channel(job['chat_id']):
        return False
    return bool(await db.read("""SELECT 1 FROM welcome_channels c
        JOIN settings s ON s.key='greeting_enabled'
        JOIN greeting_events e ON e.id=? AND e.chat_id=c.chat_id AND e.user_id=?
        LEFT JOIN partners p ON p.user_id=c.partner_id
        WHERE c.chat_id=? AND c.is_admin=1 AND c.can_invite=1 AND c.enabled=1
          AND c.auto_approve=1 AND s.value='1' AND e.sent_at IS NOT NULL
          AND (c.partner_id IS NULL OR p.status='active')""",
        (job['event_id'], job['user_id'], job['chat_id'])))


async def _attempt_welcome_approval(bot: Bot, db: Database, job: dict, request=None):
    identity = (job['chat_id'], job['user_id'], job['event_id'])

    async def remove():
        await db.execute('DELETE FROM welcome_approvals WHERE chat_id=? AND user_id=? AND event_id=?', identity)

    if not await _welcome_approval_allowed(db, job):
        await remove()
        return
    try:
        if request is not None:
            await asyncio.wait_for(resolve_join_request(request, 'approve'), timeout=5)
        else:
            approved = await asyncio.wait_for(bot.approve_chat_join_request(
                job['chat_id'], job['user_id'], request_timeout=5), timeout=5)
            if approved is False:
                raise RuntimeError('Telegram did not confirm join request approval')
    except Exception as exc:
        if isinstance(exc, TelegramBadRequest) and any(code in exc.message.upper() for code in (
            'HIDE_REQUESTER_MISSING', 'USER_ALREADY_PARTICIPANT', 'INPUT_USER_DEACTIVATED',
            'JOIN REQUEST NOT FOUND', 'REQUESTER NOT FOUND',
        )):
            await remove()
            return
        delay = min(1800, 30 * 2 ** min(job['attempts'], 6))
        if isinstance(exc, TelegramRetryAfter):
            delay = max(delay, exc.retry_after)
        await db.execute("""UPDATE welcome_approvals SET attempts=attempts+1,retry_at=?
            WHERE chat_id=? AND user_id=? AND event_id=?""", (in_seconds(delay), *identity))
        log.info('Welcome approval deferred in chat %s: %s', job['chat_id'], type(exc).__name__)
    else:
        await remove()


async def retry_welcome_approvals(bot: Bot, db: Database):
    """Recover saved approvals independently of Telegram update redelivery."""
    jobs = await db.read("""SELECT * FROM welcome_approvals WHERE retry_at<=?
        ORDER BY retry_at,created_at,chat_id,user_id LIMIT 48""", (now(),), many=True)
    for start in range(0, len(jobs), 8):
        results = await asyncio.gather(*(_attempt_welcome_approval(bot, db, job)
                                         for job in jobs[start:start + 8]), return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                log.error('Welcome approval worker failed', exc_info=result)


async def observe_channel(db: Database, chat_id: int, title: str, *, is_admin: bool,
                          can_invite: bool, timestamp: int, from_request: bool = False):
    return await db.atomic(lambda con: _observe_channel(con, chat_id, title, is_admin, can_invite,
                                                        timestamp, from_request))


def _observe_channel(con, chat_id, title, is_admin, can_invite, timestamp, from_request):
    existing = con.execute('SELECT * FROM welcome_channels WHERE chat_id=?', (chat_id,)).fetchone()
    if existing:
        previous = existing['rights_at']
        if previous is not None and (timestamp < previous or (from_request and timestamp == previous)):
            return dict(existing)
        row = con.execute("""UPDATE welcome_channels SET title=?,is_admin=?,can_invite=?,rights_at=?
            WHERE chat_id=? RETURNING *""", (title, is_admin, can_invite, timestamp, chat_id)).fetchone()
    elif is_admin:
        auto = con.execute("SELECT value FROM settings WHERE key='greeting_auto_new'").fetchone()[0]
        row = con.execute("""INSERT INTO welcome_channels(chat_id,title,is_admin,can_invite,enabled,rights_at,auto_approve)
            VALUES(?,?,?,?,?,?,0) RETURNING *""", (chat_id, title, is_admin, can_invite, auto == '1', timestamp)).fetchone()
    else:
        return {}
    return dict(row)


async def membership_changed(event: ChatMemberUpdated, db: Database):
    member = event.new_chat_member
    await observe_channel(db, event.chat.id, event.chat.title or '', is_admin=member.status == 'administrator',
                          can_invite=getattr(member, 'can_invite_users', False),
                          timestamp=int(event.date.timestamp()))


async def inspect_channel(db: Database, bot: Bot, chat_id: int):
    chat, member = await asyncio.gather(bot.get_chat(chat_id, request_timeout=5),
                                        bot.get_chat_member(chat_id, bot.id, request_timeout=5))
    if chat.type not in WELCOME_CHAT_TYPES:
        return {}
    return await observe_channel(db, chat_id, chat.title or '', is_admin=member.status == 'administrator',
                                 can_invite=getattr(member, 'can_invite_users', False), timestamp=int(time()))


async def send_welcome(bot: Bot, db: Database, request: ChatJoinRequest, event_id: str, *, paid_channel: bool = False):
    bot_user = await bot.me()
    user_name = (getattr(request.from_user, 'full_name', None) or '').strip() or 'друг'
    channel_title = (getattr(request.chat, 'title', None) or '').strip() or 'канал'
    bot_username = (getattr(bot_user, 'username', None) or '').strip()
    row = await rendered_section(
        db,
        'join_welcome',
        name=user_name,
        channel=channel_title,
        bot_username=bot_username,
    )
    text = (
        f"<b>{esc(user_name)}, доступ в «{esc(channel_title)}» выдаётся после оплаты в боте.</b>\n\n"
        "Открой каталог, чтобы выбрать тариф."
        if paid_channel else row['value']
    )
    cta_button = (
        link(WELCOME_CATALOG_BUTTON, f'https://t.me/{bot_username}?start=g_{event_id}', style='success')
        if bot_username else cb(WELCOME_CATALOG_BUTTON, 'catalog', style='success')
    )
    markup = kb((cta_button,))
    layout = await selected_layout(db)
    with storefront_scope(layout, request.user_chat_id):
        await _send_welcome_message(bot, request.user_chat_id, row, text, markup, inline=layout == INLINE_LAYOUT)


async def _send_welcome_message(bot: Bot, chat_id: int, row: dict, text: str, markup, *, inline: bool):
    method_name = {'photo': 'send_photo', 'video': 'send_video', 'animation': 'send_animation'}.get(row.get('media_type'))
    method = getattr(bot, method_name, None) if method_name else None
    if method and row.get('media_id'):
        caption = text if len(text.encode('utf-16-le')) // 2 <= 950 else None
        if caption is None and isinstance(bot, Bot):
            tag, media = rich_media(row['media_id'], row['media_type'], 'welcome_cover')
            rich = build_rich_post(tag + rich_paragraphs(text), None if inline else markup, [media])
            if rich:
                try:
                    await bot.send_rich_message(chat_id=chat_id, rich_message=rich,
                                                reply_markup=markup if inline else None, request_timeout=8)
                    return
                except (TelegramBadRequest, TelegramNotFound):
                    pass
        try:
            await method(chat_id, row['media_id'], caption=caption,
                         reply_markup=markup if caption else None, request_timeout=8)
        except TelegramBadRequest:
            pass
        else:
            if caption:
                return
    async def send(content, **kwargs):
        return await bot.send_message(chat_id, content, **kwargs)
    await send_text(send, text, markup=markup, request_timeout=8)


async def _record_delivery(db: Database, chat_id: int, user_id: int, event_id: str, *,
                           auto_approve: bool, delivery_key: str | None = None):
    timestamp = now()

    def delivered(con):
        con.execute('UPDATE greeting_events SET sent_at=COALESCE(sent_at,?) WHERE id=?', (timestamp, event_id))
        if auto_approve:
            con.execute("""INSERT OR IGNORE INTO welcome_approvals
                (chat_id,user_id,event_id,created_at,retry_at,attempts) VALUES(?,?,?,?,?,0)""",
                (chat_id, user_id, event_id, timestamp, timestamp if delivery_key else in_seconds(15)))
        if delivery_key:
            con.execute('DELETE FROM welcome_deliveries WHERE delivery_key=?', (delivery_key,))

    await db.atomic(delivered)


class WelcomeDeferred(Exception):
    def __init__(self, retry_at: int):
        self.retry_at = retry_at


class WelcomeDelivery:
    """Persist ordinary greetings and bound Telegram I/O away from polling updates."""

    def __init__(self, *, messages_per_second: float = 20, concurrency: int = 8):
        self.wakeup = asyncio.Event()
        self.claim_lock = asyncio.Lock()
        self._pace = asyncio.Lock()
        # Leave room for direct join queries with a shorter Telegram deadline.
        self._slots = asyncio.Semaphore(concurrency + 2)
        self._batch_size = concurrency
        self._spacing = 1 / messages_per_second
        self._next_send = 0.0
        self._blocked_until = 0.0

    async def send(self, bot, db, request, event_id, *, paid_channel=False):
        async with self._slots:
            async with self._pace:
                await asyncio.sleep(max(0, self._next_send - monotonic()))
                blocked = self._blocked_until - monotonic()
                if blocked > 0:
                    raise WelcomeDeferred(ceil(time() + blocked))
                self._next_send = monotonic() + self._spacing
            try:
                await send_welcome(bot, db, request, event_id, paid_channel=paid_channel)
            except TelegramRetryAfter as exc:
                self._blocked_until = max(self._blocked_until, monotonic() + exc.retry_after)
                raise WelcomeDeferred(ceil(time() + exc.retry_after)) from exc

    async def run(self, bot: Bot, db: Database):
        while True:
            self.wakeup.clear()
            try:
                if await self.process_batch(bot, db):
                    continue
            except Exception:
                log.exception('Welcome delivery worker failed')
                await asyncio.sleep(1)
            try:
                await asyncio.wait_for(self.wakeup.wait(), timeout=1)
            except TimeoutError:
                pass

    async def process_batch(self, bot: Bot, db: Database) -> int:
        jobs = await db.read("""SELECT * FROM welcome_deliveries WHERE retry_at<=?
            ORDER BY retry_at,rowid LIMIT ?""", (int(time()), self._batch_size), many=True)
        results = await asyncio.gather(*(self._process_job(bot, db, job) for job in jobs), return_exceptions=True)
        handled = 0
        for job, result in zip(jobs, results):
            if isinstance(result, Exception):
                log.error('Welcome delivery job %s failed', job.get('delivery_key'), exc_info=result)
            else:
                handled += 1
        return handled

    async def _process_job(self, bot: Bot, db: Database, job: dict):
        key = job['delivery_key']
        try:
            request = ChatJoinRequest.model_validate_json(job['request_json'])
        except (ValidationError, ValueError):
            log.warning('Dropping corrupt welcome_deliveries row %s', key)
            await db.execute('DELETE FROM welcome_deliveries WHERE delivery_key=?', (key,))
            return
        chat_id, user_id = request.chat.id, request.from_user.id
        deadline = request.date.timestamp() + WELCOME_SEND_WINDOW
        channel = await db.read("""SELECT c.auto_approve FROM welcome_channels c
            JOIN settings s ON s.key='greeting_enabled'
            LEFT JOIN partners p ON p.user_id=c.partner_id
            WHERE c.chat_id=?
              AND c.enabled=1 AND c.is_admin=1 AND c.can_invite=1 AND s.value='1'
              AND (c.partner_id IS NULL OR p.status='active')""", (chat_id,))
        if channel and deadline > time() and not await db.paid_channel(chat_id):
            try:
                async with asyncio.timeout(max(0, min(12, deadline - time()))):
                    await self.send(bot, db, request, job['event_id'])
            except WelcomeDeferred as exc:
                if exc.retry_at < deadline:
                    await db.execute('UPDATE welcome_deliveries SET retry_at=? WHERE delivery_key=?',
                                     (exc.retry_at, key))
                    return
                log.info('Welcome delivery expired during Telegram rate limit in chat %s', chat_id)
            except Exception as exc:
                log.info('Welcome delivery failed in chat %s: %s', chat_id, type(exc).__name__)
            else:
                await _record_delivery(db, chat_id, user_id, job['event_id'],
                                       auto_approve=bool(channel['auto_approve']), delivery_key=key)
                return
        elif deadline <= time():
            log.info('Welcome delivery expired in chat %s', chat_id)
        await db.execute('DELETE FROM welcome_deliveries WHERE delivery_key=?', (key,))


async def greet_request(bot: Bot, db: Database, request: ChatJoinRequest, *, paid_channel: bool = False,
                        update_id: int | None = None, delivery: WelcomeDelivery | None = None):
    chat_id, user_id = request.chat.id, request.from_user.id
    if request.chat.type not in WELCOME_CHAT_TYPES:
        await resolve_join_request(request, 'queue')
        return
    requested_at = int(request.date.timestamp())
    if not paid_channel and await db.paid_channel(chat_id):
        own_invite = request.invite_link and request.invite_link.creator.id == bot.id
        await resolve_join_request(request, 'decline' if own_invite else 'queue')
        return
    event_id = uuid4().hex
    invite = getattr(request, 'invite_link', None)
    invite_url = getattr(invite, 'invite_link', '') or ''
    invite_source = (sha256(invite_url.encode()).hexdigest()[:24]
                     if invite_url and '…' not in invite_url and '...' not in invite_url else None)
    invite_label = (getattr(invite, 'name', None) or '').strip()[:32] if invite_source else None
    query_id = getattr(request, 'query_id', None)
    delivery_key = f'{chat_id}:{user_id}:{requested_at}'
    if query_id:
        delivery_key += f':query:{query_id}'
    elif update_id is not None:
        delivery_key += f':update:{update_id}'
    queued = delivery is not None and not paid_channel and not query_id
    request_json = (request.model_dump_json(include={
        'chat': {'id', 'type', 'title'}, 'from_user': {'id', 'is_bot', 'first_name', 'last_name'},
        'user_chat_id': True, 'date': True,
    }, by_alias=True) if queued else None)

    def claim(con):
        _observe_channel(con, chat_id, request.chat.title or '', True, True, requested_at, True)
        inserted = con.execute("""INSERT OR IGNORE INTO greeting_events
            (id,chat_id,user_id,requested_at,partner_id,invite_source,invite_label,is_paid_entry)
            SELECT ?,?,?,?,CASE WHEN ? THEN NULL ELSE partner_id END,?,?,? FROM welcome_channels WHERE chat_id=?""",
                               (event_id, chat_id, user_id, requested_at, paid_channel,
                                invite_source, invite_label, int(paid_channel), chat_id))
        if time() - requested_at >= WELCOME_SEND_WINDOW:
            return None
        channel = con.execute("""SELECT c.* FROM welcome_channels c
            JOIN settings s ON s.key='greeting_enabled'
            LEFT JOIN partners p ON p.user_id=c.partner_id
            WHERE c.chat_id=? AND c.is_admin=1 AND c.can_invite=1 AND (c.enabled=1 OR ?) AND s.value='1'
              AND (? OR c.partner_id IS NULL OR p.status='active')""",
            (chat_id, paid_channel, paid_channel)).fetchone()
        if not channel:
            return None
        changed = con.execute("""INSERT OR IGNORE INTO welcome_requests(delivery_key,requested_at)
            VALUES(?,?)""", (delivery_key, requested_at)).rowcount
        if not changed:
            return dict(channel), None
        claimed_id = event_id if inserted.rowcount else con.execute("""SELECT id FROM greeting_events
            WHERE chat_id=? AND user_id=? AND requested_at=?""", (chat_id, user_id, requested_at)).fetchone()['id']
        if queued:
            con.execute("""INSERT INTO welcome_deliveries(delivery_key,event_id,request_json,retry_at)
                VALUES(?,?,?,?)""", (delivery_key, claimed_id, request_json, int(time())))
        return dict(channel), claimed_id

    if delivery:
        async with delivery.claim_lock:
            claimed = await db.atomic(claim)
    else:
        claimed = await db.atomic(claim)
    if not claimed:
        if not paid_channel:
            await resolve_join_request(request, 'queue')
        return
    channel, event_id = claimed
    if event_id is None:
        return
    if queued:
        delivery.wakeup.set()
        return
    sent = False
    try:
        timeout = min(5, requested_at + 7 - time()) if query_id else 12
        sender = delivery.send if delivery else send_welcome
        await asyncio.wait_for(sender(bot, db, request, event_id, paid_channel=paid_channel), timeout=timeout)
        await _record_delivery(db, chat_id, user_id, event_id,
                               auto_approve=bool(channel['auto_approve']) and not paid_channel)
        sent = True
    except Exception as exc:
        log.info('Welcome failed in chat %s: %s', chat_id, type(exc).__name__)
        if isinstance(exc, (TelegramRetryAfter, WelcomeDeferred)):
            await db.execute('DELETE FROM welcome_requests WHERE delivery_key=?', (delivery_key,))
    if sent and channel['auto_approve'] and not paid_channel and not await db.paid_channel(chat_id):
        current = await db.read("""SELECT 1 FROM welcome_channels c
            JOIN settings s ON s.key='greeting_enabled'
            LEFT JOIN partners p ON p.user_id=c.partner_id
            WHERE c.chat_id=? AND c.is_admin=1 AND c.can_invite=1 AND c.enabled=1
              AND c.auto_approve=1 AND s.value='1'
              AND (c.partner_id IS NULL OR p.status='active')""", (chat_id,))
        if current:
            # Polling may acknowledge the update before this handler finishes.
            # Persist the action before network I/O so a timeout or restart can
            # be recovered without sending a second welcome message.
            await db.execute("""INSERT OR IGNORE INTO welcome_approvals
                (chat_id,user_id,event_id,created_at,retry_at,attempts) VALUES(?,?,?,?,?,0)""",
                (chat_id, user_id, event_id, now(), in_seconds(15)))
            job = await db.read('SELECT * FROM welcome_approvals WHERE chat_id=? AND user_id=?',
                                (chat_id, user_id))
            if job:
                await _attempt_welcome_approval(bot, db, job, request=request)
            return
    if not paid_channel:
        await resolve_join_request(request, 'queue')
