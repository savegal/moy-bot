"""End-to-end verification suite for the RevShare partner program and dual P&L analytics."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods.base import TelegramMethod
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatInviteLink,
    ChatJoinRequest,
    ChatMemberAdministrator,
    ChatMemberMember,
    ChatMemberOwner,
    InlineKeyboardMarkup,
    Message,
    MessageOriginChannel,
    Update,
    User,
)

import main
from aurora_bot.access import AccessManager
from aurora_bot.alerts import dispatch_partner_purchase_alerts
from aurora_bot.analytics import acquisition_summary, owner_pnl_summary, partner_balance, partner_dashboard_stats
from aurora_bot.config import Config
from aurora_bot.db import DEFAULT_SETTINGS, Database, in_seconds, now, partner_settings, partners_visible
from aurora_bot.greetings import greet_request, observe_channel
from aurora_bot.service import Shop


ADMIN_ID = 99
BOT_ID = 123456
PAID_CHANNEL_ID = -100111000111
OWNER_CHANNEL_ID = -100222000222
PARTNER_A_CHANNEL_ID = -100333000333
PARTNER_B_CHANNEL_ID = -100444000444


class OfflineTelegram(BaseSession):
    """In-memory Telegram API mock with per-channel member role simulation."""

    def __init__(self, *, rich_supported: bool = False):
        super().__init__()
        self.rich_supported = rich_supported
        self.channels: dict[int, dict] = {
            PAID_CHANNEL_ID: {'title': 'Paid Channel', 'bot_admin': True, 'can_invite': True, 'owners': {ADMIN_ID}},
            OWNER_CHANNEL_ID: {'title': 'Owner Funnel', 'bot_admin': True, 'can_invite': True, 'owners': {ADMIN_ID}},
            PARTNER_A_CHANNEL_ID: {'title': 'Partner A Traffic', 'bot_admin': True, 'can_invite': True, 'owners': {1001}},
            PARTNER_B_CHANNEL_ID: {'title': 'Partner B Traffic', 'bot_admin': True, 'can_invite': True, 'owners': {1002}},
        }
        self.requests: list[tuple[str, dict, TelegramMethod]] = []
        self.messages: dict[tuple[int, int], Message] = {}
        self._msg_seq = 100
        self._seq = 0

    def next_message_id(self) -> int:
        self._msg_seq += 1
        return self._msg_seq

    def _bot_user(self) -> User:
        return User(id=BOT_ID, is_bot=True, first_name='AuroraTestBot', username='aurora_test_bot')

    async def make_request(self, bot: Bot, method: TelegramMethod, timeout: int | None = None):
        api = method.__api_method__
        payload = method.model_dump(exclude_none=True)
        if api == 'sendRichMessage' and not self.rich_supported:
            raise TelegramBadRequest(method=method, message='Bad Request: sendRichMessage unsupported in mock')
        self.requests.append((api, payload, method))

        if api == 'getMe':
            return self._bot_user()
        if api == 'getChat':
            chat_id = int(payload['chat_id'])
            meta = self.channels.get(chat_id, {'title': f'Channel {chat_id}'})
            return Chat(id=chat_id, type='channel', title=meta['title'], username=meta.get('username'))
        if api == 'getChatMember':
            chat_id = int(payload['chat_id'])
            user_id = int(payload['user_id'])
            meta = self.channels.get(chat_id, {})
            if user_id in (BOT_ID, bot.id) and meta.get('bot_admin', True):
                return ChatMemberAdministrator(
                    user=self._bot_user(),
                    can_be_edited=False,
                    is_anonymous=False,
                    can_manage_chat=True,
                    can_delete_messages=True,
                    can_manage_video_chats=False,
                    can_restrict_members=True,
                    can_promote_members=False,
                    can_change_info=False,
                    can_invite_users=bool(meta.get('can_invite', True)),
                    can_post_stories=False,
                    can_edit_stories=False,
                    can_delete_stories=False,
                    can_send_welcome_messages=False,
                )
            user_obj = User(id=user_id, is_bot=False, first_name=f'User{user_id}')
            if user_id in meta.get('owners', set()):
                return ChatMemberOwner(user=user_obj, is_anonymous=False)
            if user_id in meta.get('admins', set()):
                return ChatMemberAdministrator(
                    user=user_obj,
                    can_be_edited=False,
                    is_anonymous=False,
                    can_manage_chat=True,
                    can_delete_messages=False,
                    can_manage_video_chats=False,
                    can_restrict_members=False,
                    can_promote_members=False,
                    can_change_info=False,
                    can_invite_users=True,
                    can_post_stories=False,
                    can_edit_stories=False,
                    can_delete_stories=False,
                    can_send_welcome_messages=False,
                )
            return ChatMemberMember(user=user_obj)
        if api in ('answerCallbackQuery', 'approveChatJoinRequest', 'declineChatJoinRequest', 'deleteMessage'):
            return True
        if api in ('sendMessage', 'editMessageText', 'editMessageReplyMarkup', 'sendRichMessage'):
            chat_id = int(payload['chat_id'])
            mid = int(payload['message_id']) if api.startswith('edit') else self.next_message_id()
            prev = self.messages.get((chat_id, mid))
            text = (payload.get('rich_message') or {}).get('html') if api == 'sendRichMessage' else payload.get('text', getattr(prev, 'text', None))
            msg = Message.model_construct(
                message_id=mid,
                date=datetime.now(timezone.utc),
                chat=Chat(id=chat_id, type='private'),
                from_user=self._bot_user(),
                text=text,
                reply_markup=getattr(method, 'reply_markup', getattr(prev, 'reply_markup', None)),
            )
            self.messages[(chat_id, mid)] = msg
            return msg
        return True

    async def stream_content(self, url: str, headers=None, timeout: int = 30, chunk_size: int = 65536, raise_for_status: bool = True):
        if False:
            yield b''

    async def close(self) -> None:
        return None


def make_user(user_id: int, username: str | None = None, name: str = '') -> User:
    return User(
        id=user_id,
        is_bot=False,
        first_name=name or f'User{user_id}',
        username=username if username is not None else f'user{user_id}',
    )


class PartnerHarness:
    """In-process dispatcher driver for admin, partner, and customer flows."""

    def __init__(self, db: Database, shop: Shop, config: Config, *, rich_supported: bool = False):
        self.session = OfflineTelegram(rich_supported=rich_supported)
        self.bot = Bot(token=config.token, session=self.session, default=DefaultBotProperties(parse_mode='HTML'))
        self.db = db
        self.shop = shop
        self.config = config
        self.access = AccessManager(db, shop)
        self.dp = main.build_dispatcher(config=config, db=db, shop=shop, access=self.access)
        self._upd = 0
        self._cb = 0

    async def close(self):
        routers = list(self.dp.sub_routers)
        self.dp.sub_routers.clear()
        for router in routers:
            router._parent_router = None
        await self.bot.session.close()

    def _next_upd(self) -> int:
        self._upd += 1
        return self._upd

    async def send_text(self, user_id: int, text: str, *, username: str | None = None, name: str = '', forward_channel_id: int | None = None):
        origin = None
        if forward_channel_id is not None:
            title = self.session.channels.get(forward_channel_id, {}).get('title', 'Channel')
            origin = MessageOriginChannel(
                date=datetime.now(timezone.utc),
                chat=Chat(id=forward_channel_id, type='channel', title=title),
                message_id=10,
            )
        msg = Message(
            message_id=self.session.next_message_id(),
            date=datetime.now(timezone.utc),
            chat=Chat(id=user_id, type='private'),
            from_user=make_user(user_id, username, name),
            text=text,
            forward_origin=origin,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._next_upd(), message=msg))

    async def click(self, user_id: int, data: str, *, username: str | None = None, message: Message | None = None):
        self._cb += 1
        msg = message or self.latest_inline(user_id) or self.latest_message(user_id)
        if msg is None:
            msg = Message(
                message_id=self.session.next_message_id(),
                date=datetime.now(timezone.utc),
                chat=Chat(id=user_id, type='private'),
                from_user=self.session._bot_user(),
                text='stub',
            )
        cbq = CallbackQuery(
            id=f'cb_{self._cb}',
            from_user=make_user(user_id, username),
            chat_instance=f'ci_{user_id}',
            message=msg,
            data=data,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._next_upd(), callback_query=cbq))

    def latest_message(self, chat_id: int) -> Message | None:
        mids = [k[1] for k in self.session.messages if k[0] == chat_id]
        return self.session.messages[(chat_id, max(mids))] if mids else None

    def latest_inline(self, chat_id: int) -> Message | None:
        mids = [
            k[1] for k, m in self.session.messages.items()
            if k[0] == chat_id and isinstance(m.reply_markup, InlineKeyboardMarkup)
        ]
        return self.session.messages[(chat_id, max(mids))] if mids else None

    def callbacks(self, chat_id: int) -> list[str]:
        msg = self.latest_inline(chat_id)
        if not msg or not isinstance(msg.reply_markup, InlineKeyboardMarkup):
            return []
        return [b.callback_data for row in msg.reply_markup.inline_keyboard for b in row if b.callback_data]

    def last_answer(self) -> dict:
        answers = [pl for api, pl, _ in self.session.requests if api == 'answerCallbackQuery']
        return answers[-1] if answers else {}


def make_config(db_path: str, *, extra_admins: tuple[int, ...] = ()) -> Config:
    return Config(
        token=f'{BOT_ID}:ABCDEF_partner_test',
        admin_ids=frozenset({ADMIN_ID, *extra_admins}),
        db_path=db_path,
        allow_external_methods=True,
        cryptopay_token='cp-token',
        public_base_url='https://shop.example',
        project_2328='p1',
        key_2328='k1',
    )


async def send_channel_join(bot: Bot, db: Database, chat_id: int, user_id: int, ts_unix: int | None = None) -> str:
    dt = datetime.fromtimestamp(ts_unix, tz=timezone.utc) if ts_unix else datetime.now(timezone.utc)
    req = ChatJoinRequest(
        chat=Chat(id=chat_id, type='channel', title=f'Ch {chat_id}'),
        from_user=make_user(user_id),
        user_chat_id=user_id,
        date=dt,
    )
    await greet_request(bot, db, req)
    row = await db.read('SELECT id FROM greeting_events WHERE chat_id=? AND user_id=? ORDER BY rowid DESC LIMIT 1',
                        (chat_id, user_id))
    return row['id']


class TestPartnerMigration(unittest.IsolatedAsyncioTestCase):
    async def test_fresh_init_and_v34_migration_protect_existing_channels_and_users(self):
        with TemporaryDirectory() as td:
            fresh_path = f'{td}/fresh.sqlite3'
            fresh_db = Database(fresh_path)
            await fresh_db.init()
            await fresh_db.init()
            cfg = await partner_settings(fresh_db)
            self.assertEqual(cfg['partners_visible'], '1')
            self.assertEqual(cfg['partner_sbp_fee_pct'], '14')
            self.assertEqual(cfg['partner_crypto_fee_pct'], '3')
            self.assertEqual(cfg['partner_stars_hold_days'], '21')
            self.assertEqual(cfg['partner_min_payout_rub'], '5000')
            with closing(sqlite3.connect(fresh_path)) as con:
                self.assertEqual(con.execute('PRAGMA user_version').fetchone()[0], 35)
                self.assertEqual(con.execute('PRAGMA foreign_key_check').fetchall(), [])

            # Legacy v34 DB with pre-existing owner channel and started user
            old_path = f'{td}/v34.sqlite3'
            with closing(sqlite3.connect(old_path)) as con:
                con.executescript("""
                    PRAGMA user_version = 34;
                    CREATE TABLE users(
                        user_id INTEGER PRIMARY KEY, username TEXT NOT NULL DEFAULT '',
                        name TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, last_seen TEXT NOT NULL,
                        active_promo TEXT NOT NULL DEFAULT '', last_viewed_tariff_id INTEGER,
                        last_viewed_at TEXT, view_reminder_sent INTEGER NOT NULL DEFAULT 0,
                        view_reminder_sent_at TEXT, promo_push_sent INTEGER NOT NULL DEFAULT 0,
                        promo_push_code TEXT NOT NULL DEFAULT '', promo_push_sent_at TEXT,
                        first_start_at TEXT, promo_push_retry_at TEXT, review_push_retry_at TEXT,
                        last_review_push_at TEXT, promo_expiry_reminder_sent INTEGER NOT NULL DEFAULT 0,
                        cold_nudge_sent INTEGER NOT NULL DEFAULT 0, winback_push_sent INTEGER NOT NULL DEFAULT 0,
                        broadcast_opt_in INTEGER NOT NULL DEFAULT 0, broadcast_opt_out INTEGER NOT NULL DEFAULT 0,
                        menu_revision INTEGER NOT NULL DEFAULT 0, is_premium INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE tariffs(
                        id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
                        description TEXT NOT NULL DEFAULT '', rub INTEGER NOT NULL CHECK(rub>=1),
                        stars INTEGER NOT NULL CHECK(stars>=1), duration_days INTEGER NOT NULL DEFAULT 0 CHECK(duration_days>=0),
                        active INTEGER NOT NULL DEFAULT 1, channel_ids TEXT NOT NULL DEFAULT '',
                        media_id TEXT NOT NULL DEFAULT '', media_type TEXT NOT NULL DEFAULT '',
                        preview_media_id TEXT NOT NULL DEFAULT '', preview_media_type TEXT NOT NULL DEFAULT '',
                        delivery_urls TEXT NOT NULL DEFAULT '[]', allow_no_channel INTEGER NOT NULL DEFAULT 0,
                        preview_description TEXT NOT NULL DEFAULT '', tier TEXT NOT NULL DEFAULT '',
                        micro_offer INTEGER NOT NULL DEFAULT 0 CHECK(micro_offer=0 OR active=0)
                    );
                    CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '', media_id TEXT NOT NULL DEFAULT '', media_type TEXT NOT NULL DEFAULT '');
                    CREATE TABLE welcome_channels(chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL DEFAULT '', is_admin INTEGER NOT NULL DEFAULT 0, can_invite INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 0, auto_approve INTEGER NOT NULL DEFAULT 0, rights_at INTEGER);
                    CREATE TABLE greeting_events(id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, requested_at INTEGER NOT NULL, sent_at TEXT, engaged_at TEXT, touched_at TEXT, bot_started_at TEXT);
                    CREATE TABLE orders(id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, tariff_id INTEGER, title TEXT NOT NULL, amount_rub INTEGER NOT NULL, amount_stars INTEGER NOT NULL, duration_days INTEGER NOT NULL, channels TEXT NOT NULL, promo_code TEXT NOT NULL DEFAULT '', provider TEXT NOT NULL, external_id TEXT NOT NULL DEFAULT '', payment_url TEXT NOT NULL DEFAULT '', charge_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL, expires_at TEXT NOT NULL, paid_at TEXT, notice_sent INTEGER NOT NULL DEFAULT 0, order_kind TEXT NOT NULL DEFAULT 'tariff', whale_alert_sent INTEGER NOT NULL DEFAULT 0, checkout_id TEXT NOT NULL DEFAULT '', checkout_until TEXT, invoice_sent_at TEXT, invoice_sending_at TEXT, refund_requested_at TEXT, notice_retry_at TEXT, reconcile_at TEXT, delivery_urls TEXT NOT NULL DEFAULT '[]', greeting_event_id TEXT, cart_reminder_sent INTEGER NOT NULL DEFAULT 0, notice_sent_at TEXT, checkout_shown_at TEXT);
                    INSERT INTO users(user_id, username, name, created_at, last_seen, first_start_at)
                    VALUES(701, 'olduser', 'Old', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
                    INSERT INTO welcome_channels(chat_id, title, is_admin, can_invite, enabled) VALUES(-100888, 'Existing Owner', 1, 1, 1);
                """)
                con.commit()

            migrated = Database(old_path)
            await migrated.init()
            await migrated.init()
            ch = await migrated.read('SELECT owner_type, partner_id FROM welcome_channels WHERE chat_id=-100888')
            self.assertEqual((ch['owner_type'], ch['partner_id']), ('owner', None))
            usr = await migrated.read('SELECT source_kind, source_partner_id FROM users WHERE user_id=701')
            self.assertEqual((usr['source_kind'], usr['source_partner_id']), ('owner', None))
            with closing(sqlite3.connect(old_path)) as con:
                self.assertEqual(con.execute('PRAGMA user_version').fetchone()[0], 35)
                self.assertEqual(con.execute('PRAGMA foreign_key_check').fetchall(), [])

    async def test_v12_rebuild_and_v35_without_greeting_partner_id_migrations(self):
        with TemporaryDirectory() as td:
            # A) v12 -> v35 (rebuilds orders table, runs v13..v35 migrations cleanly, preserves historical attribution)
            v12_path = f'{td}/v12.sqlite3'
            with closing(sqlite3.connect(v12_path)) as con:
                con.executescript("""
                    PRAGMA user_version = 12;
                    CREATE TABLE users(
                        user_id INTEGER PRIMARY KEY, username TEXT NOT NULL DEFAULT '',
                        name TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, last_seen TEXT NOT NULL,
                        active_promo TEXT NOT NULL DEFAULT ''
                    );
                    CREATE TABLE tariffs(
                        id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
                        description TEXT NOT NULL DEFAULT '', rub INTEGER NOT NULL,
                        stars INTEGER NOT NULL, duration_days INTEGER NOT NULL DEFAULT 0,
                        active INTEGER NOT NULL DEFAULT 1, channel_ids TEXT NOT NULL DEFAULT '',
                        media_id TEXT NOT NULL DEFAULT '', media_type TEXT NOT NULL DEFAULT ''
                    );
                    CREATE TABLE welcome_channels(
                        chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
                        is_admin INTEGER NOT NULL DEFAULT 0, can_invite INTEGER NOT NULL DEFAULT 0,
                        enabled INTEGER NOT NULL DEFAULT 0, auto_approve INTEGER NOT NULL DEFAULT 0,
                        rights_at INTEGER
                    );
                    CREATE TABLE greeting_events(
                        id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                        requested_at INTEGER NOT NULL, sent_at TEXT, engaged_at TEXT
                    );
                    CREATE TABLE orders(
                        id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, tariff_id INTEGER NOT NULL,
                        title TEXT NOT NULL, amount_rub INTEGER NOT NULL, amount_stars INTEGER NOT NULL,
                        duration_days INTEGER NOT NULL, channels TEXT NOT NULL,
                        promo_code TEXT NOT NULL DEFAULT '', provider TEXT NOT NULL,
                        external_id TEXT NOT NULL DEFAULT '', payment_url TEXT NOT NULL DEFAULT '',
                        charge_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT NOT NULL, expires_at TEXT NOT NULL, paid_at TEXT,
                        notice_sent INTEGER NOT NULL DEFAULT 0,
                        FOREIGN KEY(user_id) REFERENCES users(user_id),
                        FOREIGN KEY(tariff_id) REFERENCES tariffs(id)
                    );
                    CREATE TABLE purchases(
                        id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL UNIQUE,
                        user_id INTEGER NOT NULL, tariff_id INTEGER NOT NULL,
                        title TEXT NOT NULL, started_at TEXT NOT NULL, expires_at TEXT,
                        FOREIGN KEY(order_id) REFERENCES orders(id)
                    );
                    CREATE TABLE grants(
                        id INTEGER PRIMARY KEY AUTOINCREMENT, purchase_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
                        invite_url TEXT NOT NULL DEFAULT '', invite_expires_at TEXT,
                        state TEXT NOT NULL DEFAULT 'need_link', last_error TEXT NOT NULL DEFAULT '',
                        joined_at TEXT, processing_at TEXT,
                        UNIQUE(purchase_id,chat_id),
                        FOREIGN KEY(purchase_id) REFERENCES purchases(id)
                    );
                    INSERT INTO users(user_id, username, name, created_at, last_seen)
                    VALUES(505, 'v12user', 'Legacy12', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
                    INSERT INTO tariffs(id, title, rub, stars, duration_days, channel_ids)
                    VALUES(1, 'Legacy VIP', 500, 250, 30, '-100111');
                    INSERT INTO welcome_channels(chat_id, title, is_admin, can_invite, enabled)
                    VALUES(-100777, 'Legacy Owner Funnel', 1, 1, 1);
                    INSERT INTO greeting_events(id, chat_id, user_id, requested_at, sent_at)
                    VALUES('ev-v12', -100777, 505, 1767225500, '2026-01-01T00:00:00+00:00');
                    INSERT INTO orders(id, user_id, tariff_id, title, amount_rub, amount_stars, duration_days, channels,
                                       provider, external_id, status, created_at, expires_at, paid_at)
                    VALUES('ord-v12-paid', 505, 1, 'Legacy VIP', 500, 250, 30, '[-100111]', '2328', 'ext-v12',
                           'paid', '2026-01-01T00:00:00+00:00', '2026-01-01T01:00:00+00:00', '2026-01-01T00:05:00+00:00'),
                          ('ord-v12-pend', 505, 1, 'Legacy VIP', 500, 250, 30, '[-100111]', 'stars', '',
                           'pending', '2026-01-01T00:00:00+00:00', '2026-01-01T01:00:00+00:00', NULL);
                    INSERT INTO purchases(id, order_id, user_id, tariff_id, title, started_at, expires_at)
                    VALUES(1, 'ord-v12-paid', 505, 1, 'Legacy VIP', '2026-01-01T00:05:00+00:00', '2026-02-01T00:05:00+00:00');
                    INSERT INTO grants(purchase_id, user_id, chat_id, state) VALUES(1, 505, -100111, 'joined');
                """)
                con.commit()

            v12_db = Database(v12_path)
            await v12_db.init()
            await v12_db.init()
            with closing(sqlite3.connect(v12_path)) as con:
                con.row_factory = sqlite3.Row
                self.assertEqual(con.execute('PRAGMA user_version').fetchone()[0], 35)
                self.assertEqual(con.execute('PRAGMA foreign_key_check').fetchall(), [])
                ord_cols = {r['name']: r for r in con.execute('PRAGMA table_info(orders)').fetchall()}
                self.assertEqual(ord_cols['tariff_id']['notnull'], 0)
                paid = con.execute("SELECT * FROM orders WHERE id='ord-v12-paid'").fetchone()
                pend = con.execute("SELECT * FROM orders WHERE id='ord-v12-pend'").fetchone()
                self.assertEqual((paid['amount_rub'], paid['status'], paid['partner_id']), (500, 'paid', None))
                self.assertEqual((pend['amount_stars'], pend['status']), (250, 'pending'))
                ev12 = con.execute("SELECT bot_started_at, partner_id FROM greeting_events WHERE id='ev-v12'").fetchone()
                self.assertEqual((ev12['bot_started_at'], ev12['partner_id']), ('2026-01-01T00:00:00+00:00', None))
                usr12 = con.execute('SELECT source_kind, source_partner_id FROM users WHERE user_id=505').fetchone()
                self.assertEqual((usr12['source_kind'], usr12['source_partner_id']), ('owner', None))
                ch12 = con.execute('SELECT owner_type, partner_id FROM welcome_channels WHERE chat_id=-100777').fetchone()
                self.assertEqual((ch12['owner_type'], ch12['partner_id']), ('owner', None))

            # B) Existing v35 DB created before greeting_events.partner_id was introduced
            v35_old_path = f'{td}/v35_no_ev_partner.sqlite3'
            base_db = Database(v35_old_path)
            await base_db.init()
            # Rewind table greeting_events to lack partner_id & insert historical records
            p_ts = '2026-06-01T00:00:00+00:00'
            p_unix = int(datetime.fromisoformat(p_ts).timestamp())
            with closing(sqlite3.connect(v35_old_path)) as con:
                con.executescript("""
                    DROP TABLE IF EXISTS welcome_deliveries;
                    ALTER TABLE greeting_events RENAME TO greeting_events_bak;
                    CREATE TABLE greeting_events(
                        id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                        requested_at INTEGER NOT NULL, sent_at TEXT, engaged_at TEXT,
                        bot_started_at TEXT, touched_at TEXT,
                        UNIQUE(chat_id,user_id,requested_at)
                    );
                    DROP TABLE greeting_events_bak;
                """)
                con.execute("INSERT INTO users(user_id,username,name,created_at,last_seen) VALUES(1001,'pa','PartnerA',?,?)", (p_ts, p_ts))
                for uid in (801, 802, 803, 804):
                    con.execute("INSERT INTO users(user_id,username,name,created_at,last_seen) VALUES(?,?,?,?,?)",
                                (uid, f'u{uid}', f'U{uid}', p_ts, p_ts))
                con.execute("INSERT INTO partners(user_id,project_name,contact,share_pct,status,created_at) VALUES(1001,'Alpha','@pa',80,'active',?)", (p_ts,))
                con.execute("INSERT INTO welcome_channels(chat_id,title,is_admin,can_invite,enabled,owner_type,partner_id) VALUES(-100333,'AlphaCh',1,1,1,'partner',1001)")
                con.execute("INSERT INTO welcome_channels(chat_id,title,is_admin,can_invite,enabled,owner_type,partner_id) VALUES(-100999,'DetachedCh',1,1,0,'owner',NULL)")
                con.executemany(
                    'INSERT INTO greeting_events(id,chat_id,user_id,requested_at,sent_at) VALUES(?,?,?,?,?)',
                    [
                        ('ev_before_partner', -100333, 801, p_unix - 3600, '2026-05-31T23:00:00+00:00'),
                        ('ev_active_partner', -100333, 802, p_unix + 3600, '2026-06-01T01:00:00+00:00'),
                        ('ev_detached_order', -100999, 803, p_unix + 3600, '2026-06-01T01:00:00+00:00'),
                        ('ev_detached_plain', -100999, 804, p_unix + 3600, '2026-06-01T01:00:00+00:00'),
                    ],
                )
                con.execute("""INSERT INTO orders(id,user_id,tariff_id,title,amount_rub,amount_stars,duration_days,channels,
                    provider,status,created_at,expires_at,paid_at,greeting_event_id,partner_id,partner_share_pct,net_rub,partner_rub)
                    VALUES('ord-det-803',803,1,'VIP',500,250,30,'[-100111]','2328','paid',?,?,?,?,1001,80,430,344)""",
                    (p_ts, p_ts, p_ts, 'ev_detached_order'))
                con.commit()

            v35_upgraded = Database(v35_old_path)
            await v35_upgraded.init()
            await v35_upgraded.init()
            with closing(sqlite3.connect(v35_old_path)) as con:
                con.row_factory = sqlite3.Row
                self.assertEqual(con.execute('PRAGMA user_version').fetchone()[0], 35)
                self.assertEqual(con.execute('PRAGMA foreign_key_check').fetchall(), [])
                events = {r['id']: r['partner_id'] for r in con.execute('SELECT id,partner_id FROM greeting_events').fetchall()}
                self.assertIsNone(events['ev_before_partner'])
                self.assertEqual(events['ev_active_partner'], 1001)
                self.assertEqual(events['ev_detached_order'], 1001)
                # Without a stored link or order on an already-detached channel, backfill remains NULL (unambiguous).
                self.assertIsNone(events['ev_detached_plain'])
                ord_preserved = con.execute("SELECT status,partner_id,partner_rub FROM orders WHERE id='ord-det-803'").fetchone()
                self.assertEqual((ord_preserved['status'], ord_preserved['partner_id'], ord_preserved['partner_rub']),
                                 ('paid', 1001, 344.0))


class TestPartnerOfferOnboardingAndSecurity(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = f'{self.tmp.name}/app.sqlite3'
        self.db = Database(self.db_path)
        await self.db.init()
        self.shop = Shop(self.db)
        await self.db.execute('UPDATE tariffs SET channel_ids=? WHERE id=1', (str(PAID_CHANNEL_ID),))
        self.app = PartnerHarness(self.db, self.shop, make_config(self.db_path))
        await self.db.register(ADMIN_ID, 'secret_owner', 'Owner', via_start=True)

    async def asyncTearDown(self):
        await self.app.close()

    async def test_offer_independence_from_contacts_5step_wizard_admin_review_and_channel_checks(self):
        # Hide contacts_visible=0: partner button MUST remain visible via partners_visible=1 without leaking owner contact!
        await self.db.set_setting('contacts_visible', '0')
        await self.db.set_setting('partnership_contact', '@secret_owner')
        await self.app.send_text(1001, '/start', username='partner_a', name='Ivan')
        await self.app.click(1001, 'profile', username='partner_a')
        self.assertIn('prt:offer', self.app.callbacks(1001))
        await self.app.click(1001, 'help_menu', username='partner_a')
        self.assertIn('prt:offer', self.app.callbacks(1001))

        # Disable partners_visible -> offer disappears and direct click alerts.
        await self.app.click(ADMIN_ID, 'adm:prt:vis:0')
        self.assertFalse(await partners_visible(self.db))
        await self.app.click(1001, 'prt:offer', username='partner_a')
        self.assertTrue(self.app.last_answer().get('show_alert'))
        await self.app.click(ADMIN_ID, 'adm:prt:vis:1')

        # Open compact offer (verify internal fee/Fragment/hold details & owner @username are NOT exposed) and walk all 5 wizard steps.
        await self.app.click(1001, 'prt:offer', username='partner_a')
        offer_msg = self.app.latest_inline(1001)
        self.assertNotIn('secret_owner', offer_msg.text)
        self.assertNotIn('Fragment', offer_msg.text)
        self.assertNotIn('холд', offer_msg.text)
        self.assertNotIn('СБП', offer_msg.text)
        self.assertIn('70%', offer_msg.text)
        self.assertIn('85%', offer_msg.text)
        self.assertIn('90%', offer_msg.text)
        self.assertIn('70 000', offer_msg.text)

        await self.app.click(1001, 'prt:apply', username='partner_a')
        await self.app.click(1001, 'prt:vol:15_50', username='partner_a')
        await self.app.click(1001, 'prt:src:tiktok', username='partner_a')
        await self.app.send_text(1001, '3-5k заявок в день стабильно', username='partner_a')
        await self.app.send_text(1001, 'Traffic Lab', username='partner_a')
        self.assertIn('prt:use_un', self.app.callbacks(1001))
        await self.app.click(1001, 'prt:use_un', username='partner_a')
        await self.app.send_text(1001, 'Есть 3 прокладки под тест', username='partner_a')
        preview = self.app.latest_inline(1001)
        self.assertIn('Traffic Lab', preview.text)
        self.assertIn('@partner_a', preview.text)
        await self.app.click(1001, 'prt:submit', username='partner_a')

        app_row = await self.db.read("SELECT * FROM partner_applications WHERE user_id=1001 AND status='new'")
        self.assertIsNotNone(app_row)
        self.assertEqual((app_row['project_name'], app_row['requested_pct'], app_row['contact']),
                         ('Traffic Lab', 80, '@partner_a'))
        # Duplicate application blocked while pending.
        await self.app.click(1001, 'prt:apply', username='partner_a')
        self.assertTrue(self.app.last_answer().get('show_alert'))

        # Admin notification arrived with 70/80/85/90 approve/reject buttons; admin approves at 80%.
        admin_notif = self.app.latest_inline(ADMIN_ID)
        self.assertIn('Traffic Lab', admin_notif.text)
        self.assertIn(f"adm:prt:appok:{app_row['id']}:90", self.app.callbacks(ADMIN_ID))
        await self.app.click(ADMIN_ID, f"adm:prt:appok:{app_row['id']}:80")
        partner = await self.db.read('SELECT * FROM partners WHERE user_id=1001')
        self.assertEqual((partner['share_pct'], partner['status']), (80, 'active'))
        self.assertIn('prt:home', self.app.callbacks(1001))

        # High-volume 90/10 tier (>= 70k/week) submits with requested_pct=90 and approves cleanly.
        await self.app.send_text(1006, '/start', username='whale', name='Whale')
        await self.app.click(1006, 'profile', username='whale')
        self.assertIn('до 90%', str(self.app.latest_inline(1006).reply_markup))
        await self.app.click(1006, 'prt:apply', username='whale')
        await self.app.click(1006, 'prt:vol:70plus', username='whale')
        await self.app.click(1006, 'prt:src:tiktok', username='whale')
        await self.app.send_text(1006, '100k/week', username='whale')
        await self.app.send_text(1006, 'WhaleMedia', username='whale')
        await self.app.click(1006, 'prt:use_un', username='whale')
        await self.app.click(1006, 'prt:skip_comment', username='whale')
        await self.app.click(1006, 'prt:submit', username='whale')
        whale_app = await self.db.read("SELECT id, requested_pct FROM partner_applications WHERE user_id=1006")
        self.assertEqual(whale_app['requested_pct'], 90)
        await self.app.click(ADMIN_ID, f"adm:prt:app:{whale_app['id']}")
        self.assertIn(f"adm:prt:appok:{whale_app['id']}:90", self.app.callbacks(ADMIN_ID))
        await self.app.click(ADMIN_ID, f"adm:prt:appok:{whale_app['id']}:90")
        self.assertEqual((await self.db.read('SELECT share_pct FROM partners WHERE user_id=1006'))['share_pct'], 90)

        # Rejection flow on another user
        await self.app.send_text(1002, '/start', username='partner_b', name='Bob')
        await self.app.click(1002, 'prt:apply', username='partner_b')
        await self.app.click(1002, 'prt:vol:test', username='partner_b')
        await self.app.click(1002, 'prt:src:mix', username='partner_b')
        await self.app.send_text(1002, 'Только тест', username='partner_b')
        await self.app.send_text(1002, 'New Team', username='partner_b')
        await self.app.click(1002, 'prt:use_un', username='partner_b')
        await self.app.click(1002, 'prt:skip_comment', username='partner_b')
        await self.app.click(1002, 'prt:submit', username='partner_b')
        app_b = await self.db.read("SELECT id FROM partner_applications WHERE user_id=1002 AND status='new'")
        await self.app.click(ADMIN_ID, f"adm:prt:apprej:{app_b['id']}")
        self.assertIsNone(await self.db.read('SELECT 1 FROM partners WHERE user_id=1002'))

        # Security checks on channel binding (prt:addch)
        await self.db.set_setting('greeting_enabled', '1')
        await observe_channel(self.db, OWNER_CHANNEL_ID, 'Owner Funnel', is_admin=True, can_invite=True, timestamp=1000)
        await self.db.execute("UPDATE welcome_channels SET owner_type='owner', enabled=1 WHERE chat_id=?", (OWNER_CHANNEL_ID,))

        # 1) Paid channel rejected
        await self.app.click(1001, 'prt:addch', username='partner_a')
        await self.app.send_text(1001, '', username='partner_a', forward_channel_id=PAID_CHANNEL_ID)
        self.assertIn('платного доступа', self.app.latest_message(1001).text)

        # 2) Owner channel rejected even if partner happens to be admin there
        self.app.session.channels[OWNER_CHANNEL_ID]['admins'] = {1001}
        await self.app.send_text(1001, '', username='partner_a', forward_channel_id=OWNER_CHANNEL_ID)
        self.assertIn('закреплён за сервисом', self.app.latest_message(1001).text)

        # 3) Foreign channel where user 1001 is NOT admin/creator rejected
        await self.app.send_text(1001, '', username='partner_a', forward_channel_id=PARTNER_B_CHANNEL_ID)
        self.assertIn('владелец или администратор', self.app.latest_message(1001).text)

        # 4) Bot without can_invite rejected
        self.app.session.channels[PARTNER_A_CHANNEL_ID]['can_invite'] = False
        await self.app.send_text(1001, '', username='partner_a', forward_channel_id=PARTNER_A_CHANNEL_ID)
        self.assertIn('Приглашать пользователей', self.app.latest_message(1001).text)

        # Valid bind succeeds!
        self.app.session.channels[PARTNER_A_CHANNEL_ID]['can_invite'] = True
        await self.app.send_text(1001, '', username='partner_a', forward_channel_id=PARTNER_A_CHANNEL_ID)
        bound = await self.db.read('SELECT * FROM welcome_channels WHERE chat_id=?', (PARTNER_A_CHANNEL_ID,))
        self.assertEqual((bound['owner_type'], bound['partner_id'], bound['enabled']), ('partner', 1001, 1))

        # Approve user 1002 as Partner B -> Partner B cannot claim Partner A's channel or toggle it!
        await self.db.execute(
            "INSERT INTO partners(user_id,project_name,contact,share_pct,status,created_at) VALUES(1002,'Team B','@partner_b',70,'active',?)",
            (now(),),
        )
        self.app.session.channels[PARTNER_A_CHANNEL_ID]['admins'] = {1002}
        await self.app.click(1002, 'prt:addch', username='partner_b')
        await self.app.send_text(1002, '', username='partner_b', forward_channel_id=PARTNER_A_CHANNEL_ID)
        self.assertIn('другому партнёру', self.app.latest_message(1002).text)
        await self.app.click(1002, f'prt:chset:{PARTNER_A_CHANNEL_ID}:enabled:0', username='partner_b')
        self.assertTrue(self.app.last_answer().get('show_alert'))
        self.assertEqual((await self.db.read('SELECT enabled FROM welcome_channels WHERE chat_id=?', (PARTNER_A_CHANNEL_ID,)))['enabled'], 1)


class TestPartnerAccountingAttributionAndPnL(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = f'{self.tmp.name}/acc.sqlite3'
        self.db = Database(self.db_path)
        await self.db.init()
        self.shop = Shop(self.db)
        await self.db.execute('UPDATE tariffs SET channel_ids=?, rub=900, stars=500 WHERE id IN (3, 5)', (str(PAID_CHANNEL_ID),))
        await self.db.execute('UPDATE tariffs SET channel_ids=?, rub=400, stars=200 WHERE id=2', (str(PAID_CHANNEL_ID),))
        await self.db.set_setting('greeting_enabled', '1')
        self.app = PartnerHarness(self.db, self.shop, make_config(self.db_path), rich_supported=True)
        await self.db.register(ADMIN_ID, 'owner', 'Owner', via_start=True)
        await self.db.register(1001, 'pa', 'Partner A', via_start=True)
        await self.db.execute(
            "INSERT INTO partners(user_id,project_name,contact,share_pct,status,created_at) VALUES(1001,'Alpha','@pa',80,'active',?)",
            (now(),),
        )
        await self.db.execute(
            """INSERT INTO welcome_channels(chat_id,title,is_admin,can_invite,enabled,auto_approve,owner_type,partner_id)
               VALUES(?,'Alpha Channel',1,1,1,0,'partner',1001)""",
            (PARTNER_A_CHANNEL_ID,),
        )
        await self.db.execute(
            """INSERT INTO welcome_channels(chat_id,title,is_admin,can_invite,enabled,auto_approve,owner_type,partner_id)
               VALUES(?,'Owner Channel',1,1,1,0,'owner',NULL)""",
            (OWNER_CHANNEL_ID,),
        )

    async def asyncTearDown(self):
        await self.app.close()

    async def _settle_ext(self, order_id: str, provider: str, ext_id: str):
        self.assertTrue(await self.shop.begin_external_invoice(order_id, provider))
        self.assertTrue(await self.shop.set_external(order_id, provider, ext_id, f'https://pay.example/{ext_id}'))
        self.assertTrue(await self.shop.settle(order_id, provider, external_id=ext_id))

    async def test_purchase_alert_targets_credited_partner_and_retries_without_duplicate(self):
        event = await send_channel_join(self.app.bot, self.db, PARTNER_A_CHANNEL_ID, 2002)
        await self.app.send_text(2002, f'/start g_{event}', username='privatebuyer')
        order = await self.shop.create_order(2002, 3, 'stars')
        bot = AsyncMock()
        self.assertEqual(await dispatch_partner_purchase_alerts(bot, self.db), 0)

        await self.shop.settle(order['id'], 'stars', charge_id='partner-alert-charge')
        free = await self.shop.create_order(2002, 2, 'admin')
        await self.shop.settle(free['id'], 'admin')
        await self.db.set_setting('purchase_alerts_enabled', '0')
        bot.send_message.side_effect = [TimeoutError(), True]
        self.assertEqual(await dispatch_partner_purchase_alerts(bot, self.db), 0)
        self.assertEqual(await dispatch_partner_purchase_alerts(bot, self.db), 0)
        self.assertEqual(bot.send_message.await_count, 1)

        await self.db.execute('UPDATE orders SET partner_alert_due_at=? WHERE id=?', (now(), order['id']))
        self.assertEqual(await dispatch_partner_purchase_alerts(bot, self.db), 1)
        recipient, text = bot.send_message.await_args.args
        self.assertEqual(recipient, 1001)
        self.assertEqual(
            text,
            '🤝 Твоя доля с продажи · <b>≈ 400 ⭐</b>\n\nПри выводе возможна комиссия сервиса.',
        )
        self.assertFalse(await self.shop.settle(order['id'], 'stars', charge_id='partner-alert-charge'))
        self.assertEqual(await dispatch_partner_purchase_alerts(bot, self.db), 0)
        self.assertEqual(bot.send_message.await_count, 2)

    async def test_attribution_anti_hijack_net_hold_rate_snapshot_refunds_payouts_and_pnl(self):
        # 1. Existing owner user (2001) runs /start first, THEN joins Partner A channel -> MUST stay owner!
        await self.app.send_text(2001, '/start', username='oldlead')
        ev_old = await send_channel_join(self.app.bot, self.db, PARTNER_A_CHANNEL_ID, 2001)
        await self.app.send_text(2001, f'/start g_{ev_old}', username='oldlead')
        u2001 = await self.shop.profile(2001)
        self.assertEqual((u2001['source_kind'], u2001['source_partner_id']), ('owner', None))
        own_ord = await self.shop.create_order(2001, 5, '2328')
        await self._settle_ext(own_ord['id'], '2328', 'own-2328')
        self.assertIsNone((await self.shop.order(own_ord['id']))['partner_id'])

        # 2. Brand-new lead (2002) enters via Partner A channel -> locked for 30 days!
        ev_p = await send_channel_join(self.app.bot, self.db, PARTNER_A_CHANNEL_ID, 2002)
        await self.app.send_text(2002, f'/start g_{ev_p}', username='newlead')
        u2002 = await self.shop.profile(2002)
        self.assertEqual((u2002['source_kind'], u2002['source_partner_id']), ('partner', 1001))

        # 2328 (900 RUB, 14% SBP fee -> 774 Net -> 80% partner = 619.2 RUB)
        ord_sbp = await self.shop.create_order(2002, 5, '2328')
        await self._settle_ext(ord_sbp['id'], '2328', 'p-2328-1')
        sbp_saved = await self.shop.order(ord_sbp['id'])
        self.assertEqual((sbp_saved['partner_id'], sbp_saved['partner_share_pct'], sbp_saved['fee_pct']), (1001, 80, 14.0))
        self.assertEqual((sbp_saved['net_rub'], sbp_saved['partner_rub']), (774.0, 619.2))

        # Subsequent purchase inside 30-day window (lead clicks Owner channel later, still locked to Partner A for 30d)
        ev_later_owner = await send_channel_join(self.app.bot, self.db, OWNER_CHANNEL_ID, 2002)
        await self.app.send_text(2002, f'/start g_{ev_later_owner}', username='newlead')
        self.assertEqual((await self.shop.profile(2002))['source_partner_id'], 1001)

        # CryptoBot (400 RUB, 3% fee -> 388 Net -> 80% = 310.4 RUB)
        ord_cp = await self.shop.create_order(2002, 2, 'cryptopay')
        await self._settle_ext(ord_cp['id'], 'cryptopay', 'p-cp-1')
        cp_saved = await self.shop.order(ord_cp['id'])
        self.assertEqual((cp_saved['net_rub'], cp_saved['partner_rub']), (388.0, 310.4))

        # Stars (500 Stars -> 80% = 400 Stars in 21d hold!)
        ord_st = await self.shop.create_order(2002, 3, 'stars')
        await self.shop.settle(ord_st['id'], 'stars', charge_id='p-chg-1')
        st_saved = await self.shop.order(ord_st['id'])
        self.assertEqual((st_saved['partner_stars'], st_saved['partner_share_pct']), (400, 80))

        # Admin manual grant -> ZERO partner credit!
        ord_adm = await self.shop.create_order(2002, 2, 'admin')
        await self.shop.settle(ord_adm['id'], 'admin')
        adm_saved = await self.shop.order(ord_adm['id'])
        self.assertIsNone(adm_saved['partner_id'])

        bal_now = await partner_balance(self.db, 1001)
        self.assertEqual((bal_now['available_rub'], bal_now['available_stars'], bal_now['hold_stars']),
                         (929.6, 0, 400))

        # Admin raises partner share to 85% and changes SBP fee to 10%: old orders NEVER retroactively recalculate!
        await self.app.click(ADMIN_ID, 'adm:prt:rate:1001')
        await self.app.send_text(ADMIN_ID, '85')
        await self.db.set_setting('partner_sbp_fee_pct', '10')
        ev_p2 = await send_channel_join(self.app.bot, self.db, PARTNER_A_CHANNEL_ID, 2003)
        await self.app.send_text(2003, f'/start g_{ev_p2}', username='lead3')
        ord_new = await self.shop.create_order(2003, 5, '2328')
        await self._settle_ext(ord_new['id'], '2328', 'p-2328-2')
        new_saved = await self.shop.order(ord_new['id'])
        self.assertEqual((new_saved['partner_share_pct'], new_saved['fee_pct'], new_saved['net_rub'], new_saved['partner_rub']),
                         (85, 10.0, 810.0, 688.5))
        # Verify old order unchanged
        self.assertEqual((await self.shop.order(ord_sbp['id']))['partner_rub'], 619.2)

        # Simulate 21 days passing on ord_st -> 400 Stars unlock!
        past_ts = (datetime.now(timezone.utc) - timedelta(days=22)).isoformat(timespec='seconds')
        await self.db.execute('UPDATE orders SET partner_available_at=? WHERE id=?', (past_ts, ord_st['id']))
        bal_unlocked = await partner_balance(self.db, 1001)
        self.assertEqual((bal_unlocked['available_rub'], bal_unlocked['available_stars'], bal_unlocked['hold_stars']),
                         (1618.1, 400, 0))

        # P&L check before payout / refund
        pnl = await owner_pnl_summary(self.db, 30)
        self.assertEqual(pnl['own_net_rub'], 774.0)
        self.assertEqual(pnl['partners_net_rub'], round(774.0 + 388.0 + 810.0, 2))  # 1972.0
        self.assertEqual(pnl['partner_share_rub'], 1618.1)
        self.assertEqual(pnl['owner_from_partners_rub'], round(1972.0 - 1618.1, 2))  # 353.9
        self.assertEqual(pnl['owner_total_rub'], round(774.0 + 353.9, 2))  # 1127.9
        self.assertEqual((pnl['partners_stars'], pnl['partner_share_stars'], pnl['owner_from_partners_stars']),
                         (500, 400, 100))

        # Check admin stats Rich output & source tabs!
        await self.app.click(ADMIN_ID, 'adm:stats:30:all')
        self.assertIn('ТВОЙ ЧИСТЫЙ ИТОГ', self.app.latest_message(ADMIN_ID).text)
        await self.app.click(ADMIN_ID, 'adm:stats:30:owner')
        self.assertIn('Мой трафик', self.app.latest_message(ADMIN_ID).text)
        await self.app.click(ADMIN_ID, 'adm:prt:report:30')
        self.assertIn('Alpha', self.app.latest_message(ADMIN_ID).text)

        # Payout flow: lower min threshold, partner requests payout, admin logs payout -> balances update cleanly.
        await self.db.set_setting('partner_min_payout_rub', '500')
        await self.app.click(1001, 'prt:payout', username='pa')
        await self.app.send_text(1001, 'TRC20 TTestWallet', username='pa')
        req = await self.db.read("SELECT * FROM partner_payout_requests WHERE partner_id=1001 AND status='open'")
        self.assertIsNotNone(req)

        await self.app.click(ADMIN_ID, f"adm:prt:pay:1001:{req['id']}")
        await self.app.send_text(ADMIN_ID, '1618.1')
        await self.app.send_text(ADMIN_ID, '400')
        await self.app.send_text(ADMIN_ID, 'TRC20 paid')
        bal_after_pay = await partner_balance(self.db, 1001)
        self.assertEqual((bal_after_pay['available_rub'], bal_after_pay['available_stars'],
                          bal_after_pay['paid_rub'], bal_after_pay['paid_stars']),
                         (0.0, 0, 1618.1, 400))
        self.assertEqual((await self.db.read('SELECT status FROM partner_payout_requests WHERE id=?', (req['id'],)))['status'], 'paid')

        # Refund AFTER payout -> partner available_stars becomes -400 (claws back on next payout)!
        self.assertTrue(await self.shop.refund_stars('p-chg-1', 500))
        bal_after_refund = await partner_balance(self.db, 1001)
        self.assertEqual(bal_after_refund['available_stars'], -400)

        # Anonymous ticket: Partner A -> Admin reply -> Partner A receives without seeing admin username
        await self.app.click(1001, 'prt:msg', username='pa')
        await self.app.send_text(1001, 'Когда следующий расчёт?', username='pa')
        ticket = await self.db.read('SELECT id FROM partner_tickets WHERE partner_id=1001')
        await self.app.click(ADMIN_ID, f"adm:prt:reply:{ticket['id']}")
        await self.app.send_text(ADMIN_ID, 'В пятницу после проверки.')
        self.assertIn('В пятницу после проверки', self.app.latest_message(1001).text)

        # Check partner dashboard & channel screens + auto_approve + product sales before pause.
        await self.app.send_text(1001, '/partner', username='pa')
        self.assertIn('Кабинет партнёра · Alpha', self.app.latest_message(1001).text)
        await self.app.click(1001, 'prt:products:30:0', username='pa')
        self.assertIn('Продажи товаров', self.app.latest_message(1001).text)
        await self.app.click(1001, 'prt:channels', username='pa')
        await self.app.click(1001, f'prt:ch:{PARTNER_A_CHANNEL_ID}', username='pa')
        await self.app.click(1001, f'prt:chset:{PARTNER_A_CHANNEL_ID}:auto_approve:1', username='pa')
        self.assertEqual((await self.db.read('SELECT auto_approve FROM welcome_channels WHERE chat_id=?', (PARTNER_A_CHANNEL_ID,)))['auto_approve'], 1)
        await self.app.click(1001, f'prt:chcheck:{PARTNER_A_CHANNEL_ID}', username='pa')

        # Custom % approval & partner settings editor & force channel detach
        await self.app.send_text(1003, '/start', username='lead_custom')
        await self.db.execute(
            """INSERT INTO partner_applications(user_id,contact,project_name,volume_tier,requested_pct,traffic_source,status,created_at)
               VALUES(1003,'@lead_custom','CustomTeam','Тест',70,'TikTok','new',?)""",
            (now(),),
        )
        custom_app = await self.db.read("SELECT id FROM partner_applications WHERE user_id=1003")
        await self.app.click(ADMIN_ID, f"adm:prt:apppct:{custom_app['id']}")
        await self.app.send_text(ADMIN_ID, '77')
        self.assertEqual((await self.db.read('SELECT share_pct FROM partners WHERE user_id=1003'))['share_pct'], 77)

        await self.app.click(ADMIN_ID, 'adm:prt')
        await self.app.click(ADMIN_ID, 'adm:prt:list:0')
        await self.app.click(ADMIN_ID, 'adm:prt:settings')
        await self.app.click(ADMIN_ID, 'adm:prt:cfg:partner_sbp_fee_pct')
        await self.app.send_text(ADMIN_ID, '12.5')
        self.assertEqual((await self.db.setting('partner_sbp_fee_pct'))['value'], '12.5')

        # Pause partner -> channels disabled, join requests stop sending welcomes, cabinet blocked; then force-detach!
        await self.app.click(ADMIN_ID, 'adm:prt:status:1001:paused')
        self.assertEqual((await self.db.read('SELECT enabled FROM welcome_channels WHERE chat_id=?', (PARTNER_A_CHANNEL_ID,)))['enabled'], 0)
        await self.app.click(1001, 'prt:home', username='pa')
        self.assertTrue(self.app.last_answer().get('show_alert'))
        before_req = len(self.app.session.requests)
        await send_channel_join(self.app.bot, self.db, PARTNER_A_CHANNEL_ID, 2004)
        self.assertFalse(any(api == 'sendMessage' and int(pl['chat_id']) == 2004 for api, pl, _ in self.app.session.requests[before_req:]))
        await self.app.click(ADMIN_ID, f'adm:prt:detach:1001:{PARTNER_A_CHANNEL_ID}')
        detached = await self.db.read('SELECT owner_type,partner_id,enabled FROM welcome_channels WHERE chat_id=?', (PARTNER_A_CHANNEL_ID,))
        self.assertEqual((detached['owner_type'], detached['partner_id'], detached['enabled']), ('owner', None, 0))


class TestPartnerEdgeCasesAndObservability(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = f'{self.tmp.name}/edge.sqlite3'
        self.db = Database(self.db_path)
        await self.db.init()
        self.shop = Shop(self.db)
        await self.db.execute('UPDATE tariffs SET channel_ids=?, rub=500, stars=300 WHERE id=2', (str(PAID_CHANNEL_ID),))
        await self.db.set_setting('greeting_enabled', '1')
        self.app = PartnerHarness(self.db, self.shop, make_config(self.db_path))
        await self.db.register(ADMIN_ID, 'owner', 'Owner', via_start=True)
        await self.db.register(1001, 'pa', 'Partner Alpha', via_start=True)
        await self.db.register(1002, 'pb', 'Partner Beta', via_start=True)
        await self.db.execute(
            "INSERT INTO partners(user_id,project_name,contact,share_pct,status,created_at) VALUES(1001,'Alpha','@pa',80,'active',?)",
            (now(),),
        )
        await self.db.execute(
            "INSERT INTO partners(user_id,project_name,contact,share_pct,status,created_at) VALUES(1002,'Beta','@pb',70,'active',?)",
            (now(),),
        )
        await self.db.execute(
            """INSERT INTO welcome_channels(chat_id,title,is_admin,can_invite,enabled,auto_approve,owner_type,partner_id)
               VALUES(?,'Alpha Channel',1,1,1,0,'partner',1001)""",
            (PARTNER_A_CHANNEL_ID,),
        )
        await self.db.execute(
            """INSERT INTO welcome_channels(chat_id,title,is_admin,can_invite,enabled,auto_approve,owner_type,partner_id)
               VALUES(?,'Beta Channel',1,1,1,0,'partner',1002)""",
            (PARTNER_B_CHANNEL_ID,),
        )

    async def asyncTearDown(self):
        await self.app.close()

    async def test_payout_rechecks_balance_and_keeps_partial_request_open(self):
        for user_id, channel in ((3101, PARTNER_A_CHANNEL_ID), (3102, PARTNER_B_CHANNEL_ID)):
            event = await send_channel_join(self.app.bot, self.db, channel, user_id)
            await self.app.send_text(user_id, f'/start g_{event}')
            order = await self.shop.create_order(user_id, 2, 'stars')
            charge = f'charge-partner-{user_id}'
            self.assertTrue(await self.shop.settle_stars(order['id'], user_id, 300, charge))
            paid_at = datetime.now(timezone.utc) - timedelta(days=25)
            self.assertFalse(await self.shop.settle_stars(order['id'], user_id, 300, charge, paid_at=paid_at))
            corrected = await self.shop.order(order['id'])
            self.assertEqual(datetime.fromisoformat(corrected['partner_available_at']) -
                             datetime.fromisoformat(corrected['paid_at']), timedelta(days=21))

        await self.db.set_setting('partner_min_payout_rub', '100')
        await self.app.click(1001, 'prt:payout')
        await self.app.click(1001, 'prt:payout:send')
        request = (await partner_balance(self.db, 1001))['open_request']
        route = f"adm:prt:pay:1001:{request['id']}"
        for amount, expected in ((241, 0), (100, 100), (140, 240)):
            await self.app.click(ADMIN_ID, route)
            await self.app.send_text(ADMIN_ID, '0')
            await self.app.send_text(ADMIN_ID, str(amount))
            await self.app.click(ADMIN_ID, 'adm:prt:paybtn:note')
            bal = await partner_balance(self.db, 1001)
            self.assertEqual(bal['paid_stars'], expected)
            if expected < 240:
                self.assertEqual(bal['open_request']['requested_stars'], 240 - expected)
            else:
                self.assertIsNone(bal['open_request'])
        await self.app.click(ADMIN_ID, route)
        self.assertEqual((await partner_balance(self.db, 1001))['paid_stars'], 240)

        self.assertTrue(await self.shop.refund_stars('charge-partner-3101', 300))
        self.assertEqual((await partner_balance(self.db, 1001))['available_stars'], -240)
        self.assertEqual((await owner_pnl_summary(self.db, None))['all_due_stars'], 210)

        # The form was valid when opened, but the refund removes the available balance before submission.
        await self.app.click(1002, 'prt:payout')
        self.assertTrue(await self.shop.refund_stars('charge-partner-3102', 300))
        await self.app.click(1002, 'prt:payout:send')
        self.assertIsNone((await partner_balance(self.db, 1002))['open_request'])

    async def test_detaching_channel_preserves_historical_leads_and_old_tokens_cannot_relock(self):
        event = await send_channel_join(self.app.bot, self.db, PARTNER_A_CHANNEL_ID, 3201)
        await self.app.send_text(3201, f'/start g_{event}')
        await self.app.click(ADMIN_ID, f'adm:prt:detach:1001:{PARTNER_A_CHANNEL_ID}')
        self.assertEqual((await partner_dashboard_stats(self.db, 1001, 7))['applicants'], 1)
        self.assertEqual((await acquisition_summary(self.db, 7, source='partner'))['applicants'], 1)
        self.assertEqual((await acquisition_summary(self.db, 7, source='owner'))['applicants'], 0)

        old_unix = int((datetime.now(timezone.utc) - timedelta(days=31)).timestamp())
        stale = await send_channel_join(self.app.bot, self.db, PARTNER_B_CHANNEL_ID, 3202, old_unix)
        await self.db.execute('UPDATE greeting_events SET sent_at=? WHERE id=?', (in_seconds(-31 * 86400), stale))
        await self.app.send_text(3202, f'/start g_{stale}')
        self.assertEqual((await self.shop.profile(3202))['source_kind'], 'owner')
        self.assertIsNone((await self.db.read('SELECT bot_started_at FROM greeting_events WHERE id=?', (stale,)))['bot_started_at'])

    async def test_zero_rendering_url_contact_norm_order_user_cards_expiry_and_pause_before_settle(self):
        # 1) Zero-value card text renders '0', never empty '<b></b>' (esc(0) bug guard).
        await self.app.click(1001, f'prt:ch:{PARTNER_A_CHANNEL_ID}', username='pa')
        ch_card = self.app.latest_inline(1001).text
        self.assertIn('Заявки (уникальные) · <b>0</b>', ch_card)
        self.assertIn('Оплат (покупателей) · <b>0</b>', ch_card)
        await self.app.click(ADMIN_ID, 'adm:prt:card:1003:7')  # non-existent ignores gracefully
        await self.db.register(1004, 'zero_ch', 'ZeroCh', via_start=True)
        await self.db.execute(
            "INSERT INTO partners(user_id,project_name,contact,share_pct,status,created_at) VALUES(1004,'ZeroTeam','@zero',70,'active',?)",
            (now(),),
        )
        await self.app.click(ADMIN_ID, 'adm:prt:card:1004:7')
        self.assertIn('Каналы · <b>0</b>', self.app.latest_inline(ADMIN_ID).text)

        # 2) Application accepts https://t.me/ link normalization & button-step text hints without dropping FSM.
        await self.app.send_text(1005, '/start', username='applicant5', name='App5')
        await self.app.click(1005, 'prt:apply', username='applicant5')
        await self.app.send_text(1005, 'typed text at step 1', username='applicant5')
        self.assertIn('кнопкой', self.app.latest_message(1005).text)
        await self.app.click(1005, 'prt:vol:up15', username='applicant5')
        await self.app.click(1005, 'prt:src:reels', username='applicant5')
        await self.app.send_text(1005, '2000 leads daily', username='applicant5')
        await self.app.send_text(1005, 'LinkTeam', username='applicant5')
        await self.app.send_text(1005, 'https://t.me/team_link_contact', username='applicant5')
        await self.app.click(1005, 'prt:skip_comment', username='applicant5')
        await self.app.click(1005, 'prt:submit', username='applicant5')
        saved_app = await self.db.read("SELECT contact FROM partner_applications WHERE user_id=1005")
        self.assertEqual(saved_app['contact'], '@team_link_contact')

        # 3) Non-paying lead's 30d attribution lock expires -> can move to Partner Beta; paying user NEVER moves!
        ev_a = await send_channel_join(self.app.bot, self.db, PARTNER_A_CHANNEL_ID, 3001)
        await self.app.send_text(3001, f'/start g_{ev_a}', username='nonpayer')
        self.assertEqual((await self.shop.profile(3001))['source_partner_id'], 1001)
        await self.db.execute('UPDATE users SET source_locked_until=? WHERE user_id=3001', (in_seconds(-10),))
        ev_b = await send_channel_join(self.app.bot, self.db, PARTNER_B_CHANNEL_ID, 3001)
        await self.app.send_text(3001, f'/start g_{ev_b}', username='nonpayer')
        self.assertEqual((await self.shop.profile(3001))['source_partner_id'], 1002)

        # Now user 3001 pays -> becomes paying user; expiring lock later NEVER lets Partner Alpha hijack them!
        ord_b = await self.shop.create_order(3001, 2, 'cryptopay')
        self.assertTrue(await self.shop.begin_external_invoice(ord_b['id'], 'cryptopay'))
        self.assertTrue(await self.shop.set_external(ord_b['id'], 'cryptopay', 'ext-b-1', 'https://pay.example/b1'))
        self.assertTrue(await self.shop.settle(ord_b['id'], 'cryptopay', external_id='ext-b-1'))
        # Admin order, user & greeting cards show partner attribution + deep link button.
        await self.app.click(ADMIN_ID, f"adm:order:{ord_b['id']}")
        self.assertIn('Beta', self.app.latest_inline(ADMIN_ID).text)
        self.assertIn('adm:prt:card:1002:7', self.app.callbacks(ADMIN_ID))
        await self.app.click(ADMIN_ID, 'adm:user:3001')
        self.assertIn('Beta', self.app.latest_inline(ADMIN_ID).text)
        self.assertIn('adm:prt:card:1002:7', self.app.callbacks(ADMIN_ID))
        await self.app.click(ADMIN_ID, f'adm:greet:{PARTNER_B_CHANNEL_ID}')
        self.assertIn('Канал партнёра', self.app.latest_inline(ADMIN_ID).text)

        # Now expire 30d lock on paying user -> subsequent join request reverts source to owner, NEVER hijacks to Alpha!
        await self.db.execute('UPDATE users SET source_locked_until=? WHERE user_id=3001', (in_seconds(-10),))
        ev_a2 = await send_channel_join(self.app.bot, self.db, PARTNER_A_CHANNEL_ID, 3001)
        await self.app.send_text(3001, f'/start g_{ev_a2}', username='nonpayer')
        self.assertEqual((await self.shop.profile(3001))['source_kind'], 'owner')

        # 4) Pending order created while partner active, then partner paused BEFORE settle -> zero partner share!
        ev_a3 = await send_channel_join(self.app.bot, self.db, PARTNER_A_CHANNEL_ID, 3002)
        await self.app.send_text(3002, f'/start g_{ev_a3}', username='pausedlead')
        pend_ord = await self.shop.create_order(3002, 2, 'stars')
        self.assertEqual(pend_ord['partner_id'], 1001)
        await self.app.click(ADMIN_ID, 'adm:prt:status:1001:paused')
        self.assertTrue(await self.shop.settle(pend_ord['id'], 'stars', charge_id='chg-paused-lead'))
        settled_ord = await self.shop.order(pend_ord['id'])
        self.assertIsNone(settled_ord['partner_id'])
        self.assertEqual((settled_ord['partner_stars'], settled_ord['partner_rub']), (0, 0.0))

        # 5) Micro-offer order from Partner Beta lead credits Partner Beta accurately.
        ev_b2 = await send_channel_join(self.app.bot, self.db, PARTNER_B_CHANNEL_ID, 3003)
        await self.app.send_text(3003, f'/start g_{ev_b2}', username='microlead')
        micro_tid = await self.db.atomic(lambda con: con.execute(
            """INSERT INTO tariffs(title,description,rub,stars,duration_days,active,channel_ids,micro_offer)
               VALUES('Hidden', 'Desc', 149, 120, 7, 0, ?, 1)""", (str(PAID_CHANNEL_ID),),
        ).lastrowid)
        await self.db.set_setting('micro_offer_tariff_id', str(micro_tid))
        await self.db.set_setting('micro_offer_enabled', '1')
        touch_id = await self.db.atomic(lambda con: con.execute(
            "INSERT INTO campaign_touches(user_id,campaign,prepared_at,sent_at) VALUES(3003,'micro_offer',?,?)",
            (now(), now()),
        ).lastrowid)
        await self.db.execute(
            'INSERT INTO micro_offers(user_id,touch_id,tariff_id,terms,expires_at) VALUES(?,?,?,?,?)',
            (3003, touch_id, micro_tid,
             f'{{"title":"Hidden","rub":149,"stars":120,"duration_days":7,"channel_ids":"{PAID_CHANNEL_ID}","delivery_urls":"[]","allow_no_channel":0}}',
             in_seconds(3600)),
        )
        m_ord = await self.shop.create_micro_order(3003, touch_id, 'cryptopay')
        self.assertTrue(await self.shop.begin_external_invoice(m_ord['id'], 'cryptopay'))
        self.assertTrue(await self.shop.set_external(m_ord['id'], 'cryptopay', 'cp-micro-p1', 'https://pay.example/mp1'))
        self.assertTrue(await self.shop.settle(m_ord['id'], 'cryptopay', external_id='cp-micro-p1'))
        m_saved = await self.shop.order(m_ord['id'])
        self.assertEqual((m_saved['partner_id'], m_saved['partner_share_pct'], m_saved['net_rub'], m_saved['partner_rub']),
                         (1002, 70, 144.53, 101.17))

    async def test_two_admin_payout_races_admin_refund_race_and_channel_bind_race(self):
        from aurora_bot.handlers_partner import bind_partner_channel

        admin_two = 98
        await self.app.close()
        self.app = PartnerHarness(self.db, self.shop, make_config(self.db_path, extra_admins=(admin_two,)))
        race_app = self.app
        await self.db.register(admin_two, 'admin2', 'Admin2', via_start=True)
        await self.db.set_setting('partner_min_payout_rub', '100')

        # Partner Alpha earns 688.0 RUB (1000 RUB @ 14% fee -> 860 Net -> 80% = 688.0 RUB)
        await self.db.execute('UPDATE tariffs SET channel_ids=?, rub=1000, stars=500 WHERE id=5', (str(PAID_CHANNEL_ID),))
        ev1 = await send_channel_join(race_app.bot, self.db, PARTNER_A_CHANNEL_ID, 3301)
        await race_app.send_text(3301, f'/start g_{ev1}')
        ord1 = await self.shop.create_order(3301, 5, '2328')
        self.assertTrue(await self.shop.begin_external_invoice(ord1['id'], '2328'))
        self.assertTrue(await self.shop.set_external(ord1['id'], '2328', 'race-ext-1', 'https://pay.example/r1'))
        self.assertTrue(await self.shop.settle(ord1['id'], '2328', external_id='race-ext-1'))

        await race_app.click(1001, 'prt:payout', username='pa')
        await race_app.click(1001, 'prt:payout:send', username='pa')
        req = (await partner_balance(self.db, 1001))['open_request']
        route = f"adm:prt:pay:1001:{req['id']}"

        # Both Admin 1 and Admin 2 open the SAME request before either commits
        await race_app.click(ADMIN_ID, route)
        await race_app.send_text(ADMIN_ID, '300')
        await race_app.send_text(ADMIN_ID, '0')
        await race_app.click(admin_two, route)
        await race_app.send_text(admin_two, '300')
        await race_app.send_text(admin_two, '0')

        # Admin 1 commits partial payout (300 RUB) -> remaining requested_rub = 388.0
        await race_app.click(ADMIN_ID, 'adm:prt:paybtn:note')
        self.assertEqual((await partner_balance(self.db, 1001))['paid_rub'], 300.0)
        self.assertEqual((await self.db.read('SELECT COUNT(*) AS n FROM partner_payouts WHERE partner_id=1001'))['n'], 1)

        # Admin 2 submits stale form after partial payout -> MUST reject, no 2nd payout row!
        await race_app.click(admin_two, 'adm:prt:paybtn:note')
        self.assertEqual((await partner_balance(self.db, 1001))['paid_rub'], 300.0)
        self.assertEqual((await self.db.read('SELECT COUNT(*) AS n FROM partner_payouts WHERE partner_id=1001'))['n'], 1)

        # Both admins re-open remaining 388 RUB; Admin 1 pays in full, Admin 2's commit MUST reject!
        await race_app.click(ADMIN_ID, route)
        await race_app.send_text(ADMIN_ID, '388')
        await race_app.send_text(ADMIN_ID, '0')
        await race_app.click(admin_two, route)
        await race_app.send_text(admin_two, '388')
        await race_app.send_text(admin_two, '0')

        await race_app.click(ADMIN_ID, 'adm:prt:paybtn:note')
        await race_app.click(admin_two, 'adm:prt:paybtn:note')
        bal_final = await partner_balance(self.db, 1001)
        self.assertEqual((bal_final['paid_rub'], bal_final['available_rub'], bal_final['open_request']),
                         (688.0, 0.0, None))
        self.assertEqual((await self.db.read('SELECT COUNT(*) AS n FROM partner_payouts WHERE partner_id=1001'))['n'], 2)

        # Admin opens payout form for Partner Beta, THEN Stars order is refunded BEFORE Admin confirms!
        ev2 = await send_channel_join(race_app.bot, self.db, PARTNER_B_CHANNEL_ID, 3302)
        await race_app.send_text(3302, f'/start g_{ev2}')
        ord2 = await self.shop.create_order(3302, 2, 'stars')
        self.assertTrue(await self.shop.settle_stars(ord2['id'], 3302, 300, 'chg-beta-race'))
        past = (datetime.now(timezone.utc) - timedelta(days=22)).isoformat(timespec='seconds')
        await self.db.execute('UPDATE orders SET partner_available_at=? WHERE id=?', (past, ord2['id']))
        await race_app.click(1002, 'prt:payout', username='pb')
        await race_app.click(1002, 'prt:payout:send', username='pb')
        req_b = (await partner_balance(self.db, 1002))['open_request']

        await race_app.click(ADMIN_ID, f"adm:prt:pay:1002:{req_b['id']}")
        await race_app.send_text(ADMIN_ID, '0')
        await race_app.send_text(ADMIN_ID, '210')

        # Refund happens while Admin is on Step 3 (confirmation)!
        self.assertTrue(await self.shop.refund_stars('chg-beta-race', 300))
        await race_app.click(ADMIN_ID, 'adm:prt:paybtn:note')
        self.assertEqual((await self.db.read('SELECT COUNT(*) AS n FROM partner_payouts WHERE partner_id=1002'))['n'], 0)
        self.assertEqual((await partner_balance(self.db, 1002))['paid_stars'], 0)

        # Channel binding rechecks paid_channel and partner active status inside atomic transaction!
        race_chat_paid = -100555000555
        race_chat_paused = -100666000666
        race_app.session.channels[race_chat_paid] = {'title': 'Race Paid', 'bot_admin': True, 'can_invite': True, 'owners': {1001}}
        race_app.session.channels[race_chat_paused] = {'title': 'Race Paused', 'bot_admin': True, 'can_invite': True, 'owners': {1001}}

        orig_get_chat_member = race_app.bot.get_chat_member

        async def racing_get_chat_member(cid, uid, **kwargs):
            res = await orig_get_chat_member(cid, uid, **kwargs)
            if cid == race_chat_paid and uid == 1001:
                await self.db.execute('UPDATE tariffs SET channel_ids=? WHERE id=4', (str(race_chat_paid),))
            elif cid == race_chat_paused and uid == 1001:
                await self.db.execute("UPDATE partners SET status='paused' WHERE user_id=1001")
            return res

        race_app.bot.get_chat_member = racing_get_chat_member
        with self.assertRaisesRegex(ValueError, 'платного доступа'):
            await bind_partner_channel(race_app.bot, self.db, 1001, race_chat_paid)
        self.assertIsNone(await self.db.read('SELECT 1 FROM welcome_channels WHERE chat_id=?', (race_chat_paid,)))

        with self.assertRaisesRegex(ValueError, 'приостановлен'):
            await bind_partner_channel(race_app.bot, self.db, 1001, race_chat_paused)
        self.assertIsNone(await self.db.read('SELECT 1 FROM welcome_channels WHERE chat_id=?', (race_chat_paused,)))

    async def test_rich_analytics_layout_button_row_limits_and_pagination(self):
        # Verify Rich HTML analytics screens respect Telegram <= 10 <tg-button-row> limit,
        # avoid adjacent glued tables, and paginate partner reports & channels cleanly.
        await self.app.close()
        self.app = PartnerHarness(self.db, self.shop, make_config(self.db_path), rich_supported=True)
        for idx in range(3, 13):
            uid = 1000 + idx
            await self.db.register(uid, f'p{idx}', f'Partner {idx}', via_start=True)
            await self.db.execute(
                "INSERT INTO partners(user_id,project_name,contact,share_pct,status,created_at) VALUES(?,?,?,?, 'active', ?)",
                (uid, f'Team{idx:02d}', f'@p{idx}', 80, now()),
            )
        for ch_idx in range(1, 9):
            await self.db.execute(
                """INSERT INTO welcome_channels(chat_id,title,is_admin,can_invite,enabled,auto_approve,owner_type,partner_id)
                   VALUES(?,?,1,1,1,0,'partner',1001)""",
                (-100777000000 - ch_idx, f'Extra Funnel {ch_idx}'),
            )

        await send_channel_join(self.app.bot, self.db, PARTNER_A_CHANNEL_ID, 3901)
        await self.db.execute('UPDATE welcome_channels SET title=? WHERE chat_id=?', ('Alpha Traffic', PARTNER_A_CHANNEL_ID))

        for cb_data, expected_phrases, forbidden_phrases in (
            ('prt:home', ('<h3>Воронка по вашим каналам</h3>', 'Доступно ₽', 'Доступно ⭐'), ('твои', 'твой')),
            ('adm:stats:30:all', ('<h3>База проекта (всего)</h3>', '🧾 Долг партнёрам (всего)', '≈ Эквивалент с учётом ⭐'), ()),
            ('adm:stats:30:partner', ('<h3>Партнёрский расчёт (Net / P&L)</h3>',), ()),
            ('adm:prt:report:30', ('<h3>Итого за период</h3>', 'Страница 1 из 3', '<h3>🟢 '), ()),
            ('adm:prt:report:30:1', ('Страница 2 из 3',), ()),
            ('prt:channels', ('Страница 1 из 2',), ()),
            ('prt:channels:1', ('Страница 2 из 2',), ()),
            ('adm:prt:card:1001:30', ('<h3>Каналы</h3>',), ()),
            ('adm:funnel:30:0', ('📢 Alpha Traffic · 1',), (f'#{PARTNER_A_CHANNEL_ID}',)),
        ):
            with self.subTest(cb_data=cb_data):
                user = 1001 if cb_data.startswith('prt:') else ADMIN_ID
                await self.app.click(user, cb_data)
                html_doc = self.app.latest_message(user).text
                for phrase in expected_phrases:
                    self.assertIn(phrase, html_doc)
                for phrase in forbidden_phrases:
                    self.assertNotIn(phrase, html_doc)
                self.assertNotIn('</table><table', html_doc)
                self.assertLessEqual(html_doc.count('<tg-button-row>'), 10)
                for row_chunk in html_doc.split('<tg-button-row>')[1:]:
                    self.assertLessEqual(row_chunk.count('<tg-button '), 8)

        await self.app.send_text(1099, '/start', username='guest99')
        await self.app.click(1099, 'prt:offer', username='guest99')
        rich_offer = self.app.latest_message(1099).text
        self.assertIn('90% вам · 10% сервису', rich_offer)
        for hidden in ('<details>', 'Fragment', 'СБП', 'CryptoBot', 'автодожим', 'холд'):
            self.assertNotIn(hidden, rich_offer)
