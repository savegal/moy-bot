"""End-to-end verification suite for the hidden micro-offer feature."""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods.base import TelegramMethod
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatInviteLink,
    ChatJoinRequest,
    ChatMemberAdministrator,
    ChatMemberMember,
    InlineKeyboardMarkup,
    Message,
    MessageOriginChannel,
    PhotoSize,
    PreCheckoutQuery,
    StarTransactions,
    SuccessfulPayment,
    Update,
    User,
)

import main
from aurora_bot.access import AccessManager
from aurora_bot.analytics import attribute_campaign_order, campaign_summary
from aurora_bot.config import Config
from aurora_bot.db import DEFAULT_SETTINGS, Database, in_seconds, now
from aurora_bot.handlers_admin import AUDIT_ACTIONS
from aurora_bot.micro_offers import dispatch_micro_offers, micro_settings
from aurora_bot.payments import Payments
from aurora_bot.service import Shop, ShopError
from aurora_bot.workers import dispatch_marketing, maintain_access, reconcile_external, reconcile_stars


ADMIN_ID = 99
BOT_ID = 123456
CHANNEL_ID = -100777888999


class OfflineTelegram(BaseSession):
    """In-memory Telegram Bot API session capturing outgoing API requests."""

    def __init__(self):
        super().__init__()
        self.channels: dict[int, dict] = {
            CHANNEL_ID: {'title': 'VIP Private', 'username': None, 'bot_admin': True},
        }
        self.requests: list[tuple[str, dict, TelegramMethod]] = []
        self.messages: dict[tuple[int, int], Message] = {}
        self.failures: list[tuple[str, Exception]] = []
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
        for index, (target_api, exc) in enumerate(self.failures):
            if target_api in (api, '*'):
                self.failures.pop(index)
                raise exc
        if api == 'sendRichMessage':
            raise TelegramBadRequest(method=method, message='Bad Request: sendRichMessage unsupported in mock')
        self.requests.append((api, payload, method))

        if api == 'getMe':
            return self._bot_user()
        if api == 'getChat':
            chat_id = int(payload['chat_id'])
            meta = self.channels.get(chat_id, {'title': f'Channel {chat_id}', 'username': None})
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
                    can_restrict_members=bool(meta.get('can_restrict_members', True)),
                    can_promote_members=False,
                    can_change_info=False,
                    can_invite_users=bool(meta.get('can_invite_users', True)),
                    can_post_stories=False,
                    can_edit_stories=False,
                    can_delete_stories=False,
                    can_send_welcome_messages=False,
                )
            return ChatMemberMember(user=User(id=user_id, is_bot=False, first_name=f'User{user_id}'))
        if api == 'createChatInviteLink':
            self._seq += 1
            return ChatInviteLink(
                invite_link=f'https://t.me/+invite_{self._seq}',
                creator=self._bot_user(),
                creates_join_request=bool(payload.get('creates_join_request', False)),
                is_primary=False,
                is_revoked=False,
            )
        if api == 'createInvoiceLink':
            self._seq += 1
            return f'https://t.me/$mock_stars_invoice_{self._seq}'
        if api == 'getStarTransactions':
            return StarTransactions(transactions=[])
        if api in ('answerCallbackQuery', 'answerPreCheckoutQuery', 'approveChatJoinRequest',
                   'declineChatJoinRequest', 'deleteMessage', 'banChatMember', 'unbanChatMember'):
            return True
        if api in ('sendMessage', 'sendPhoto', 'sendInvoice'):
            chat_id = int(payload['chat_id'])
            mid = self.next_message_id()
            photo = (
                [PhotoSize(file_id=str(payload.get('photo', 'p1')), file_unique_id='u1', width=640, height=480)]
                if api == 'sendPhoto' else None
            )
            msg = Message.model_construct(
                message_id=mid,
                date=datetime.now(timezone.utc),
                chat=Chat(id=chat_id, type='private'),
                from_user=self._bot_user(),
                text=payload.get('text'),
                caption=payload.get('caption'),
                photo=photo,
                reply_markup=getattr(method, 'reply_markup', None),
            )
            self.messages[(chat_id, mid)] = msg
            return msg
        if api in ('editMessageText', 'editMessageReplyMarkup'):
            chat_id = int(payload['chat_id'])
            mid = int(payload['message_id'])
            prev = self.messages.get((chat_id, mid))
            msg = Message.model_construct(
                message_id=mid,
                date=datetime.now(timezone.utc),
                chat=Chat(id=chat_id, type='private'),
                from_user=self._bot_user(),
                text=payload.get('text', getattr(prev, 'text', None)),
                caption=getattr(prev, 'caption', None),
                photo=getattr(prev, 'photo', None),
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


class FakeBankAdapter:
    """Test double implementing BankCheckoutAdapter protocol."""

    provider = 'yookassa'
    retries_creation = False

    def __init__(self):
        self.create_invoice = AsyncMock(return_value=('bank-1', 'https://bank.example/pay'))
        self.lookup_invoice = AsyncMock(return_value=None)

    async def checkout_enabled(self) -> bool:
        return True

    def authenticate_webhook(self, *args, **kwargs) -> bool:
        return False


def make_user(user_id: int, name: str = '') -> User:
    return User(id=user_id, is_bot=False, first_name=name or f'User{user_id}', username=f'user{user_id}')


class DispatcherHarness:
    """Feeds realistic aiogram Update objects into build_dispatcher."""

    def __init__(self, db: Database, shop: Shop, config: Config, *, bank_adapter=None):
        self.session = OfflineTelegram()
        self.bot = Bot(token=config.token, session=self.session, default=DefaultBotProperties(parse_mode='HTML'))
        self.db = db
        self.shop = shop
        self.config = config
        self.access = AccessManager(db, shop)
        self.payments = Payments(config, shop, bank_adapter=bank_adapter)
        self.dp = main.build_dispatcher(config=config, db=db, shop=shop, access=self.access, payments=self.payments)
        self._upd_seq = 0
        self._cb_seq = 0

    async def close(self):
        routers = list(self.dp.sub_routers)
        self.dp.sub_routers.clear()
        for router in routers:
            router._parent_router = None
        await self.bot.session.close()

    def _next_update_id(self) -> int:
        self._upd_seq += 1
        return self._upd_seq

    async def send_text(self, user_id: int, text: str, *, name: str = '', forward_channel_id: int | None = None):
        mid = self.session.next_message_id()
        origin = None
        if forward_channel_id is not None:
            origin = MessageOriginChannel(
                date=datetime.now(timezone.utc),
                chat=Chat(id=forward_channel_id, type='channel', title='VIP Private'),
                message_id=10,
            )
        msg = Message(
            message_id=mid,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user_id, type='private'),
            from_user=make_user(user_id, name),
            text=text,
            forward_origin=origin,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._next_update_id(), message=msg))

    async def send_photo(self, user_id: int, file_id: str = 'cover_photo_1', caption: str | None = None):
        mid = self.session.next_message_id()
        msg = Message(
            message_id=mid,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user_id, type='private'),
            from_user=make_user(user_id),
            photo=[PhotoSize(file_id=file_id, file_unique_id=f'u_{file_id}', width=800, height=600)],
            caption=caption,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._next_update_id(), message=msg))

    async def click(self, user_id: int, data: str, *, message: Message | None = None):
        self._cb_seq += 1
        if message is None:
            message = self.latest_inline_message(user_id) or self.latest_message(user_id)
        if message is None:
            message = Message(
                message_id=self.session.next_message_id(),
                date=datetime.now(timezone.utc),
                chat=Chat(id=user_id, type='private'),
                from_user=self.session._bot_user(),
                text='stub',
            )
        cbq = CallbackQuery(
            id=f'cb_{self._cb_seq}',
            from_user=make_user(user_id),
            chat_instance=f'ci_{user_id}',
            message=message,
            data=data,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._next_update_id(), callback_query=cbq))

    async def send_pre_checkout(self, user_id: int, payload: str, amount: int) -> dict:
        self._cb_seq += 1
        before = len(self.session.requests)
        pcq = PreCheckoutQuery(
            id=f'pcq_{self._cb_seq}',
            from_user=make_user(user_id),
            currency='XTR',
            total_amount=amount,
            invoice_payload=payload,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._next_update_id(), pre_checkout_query=pcq))
        answers = [req[1] for req in self.session.requests[before:] if req[0] == 'answerPreCheckoutQuery']
        return answers[-1] if answers else {}

    async def send_successful_payment(self, user_id: int, payload: str, amount: int, charge_id: str = 'tg_chg_1'):
        msg = Message(
            message_id=self.session.next_message_id(),
            date=datetime.now(timezone.utc),
            chat=Chat(id=user_id, type='private'),
            from_user=make_user(user_id),
            successful_payment=SuccessfulPayment(
                currency='XTR',
                total_amount=amount,
                invoice_payload=payload,
                telegram_payment_charge_id=charge_id,
                provider_payment_charge_id=f'prov_{charge_id}',
            ),
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._next_update_id(), message=msg))

    async def send_join_request(self, user_id: int, chat_id: int = CHANNEL_ID, invite_link: str = 'https://t.me/+invite_1'):
        cjr = ChatJoinRequest(
            chat=Chat(id=chat_id, type='channel', title='VIP Private'),
            from_user=make_user(user_id),
            user_chat_id=user_id,
            date=datetime.now(timezone.utc),
            invite_link=ChatInviteLink(
                invite_link=invite_link,
                creator=self.session._bot_user(),
                creates_join_request=True,
                is_primary=False,
                is_revoked=False,
            ),
        )
        await self.dp.feed_update(self.bot, Update(update_id=self._next_update_id(), chat_join_request=cjr))

    def latest_message(self, chat_id: int) -> Message | None:
        mids = [k[1] for k in self.session.messages if k[0] == chat_id]
        return self.session.messages[(chat_id, max(mids))] if mids else None

    def latest_inline_message(self, chat_id: int) -> Message | None:
        mids = [
            k[1] for k, m in self.session.messages.items()
            if k[0] == chat_id and isinstance(m.reply_markup, InlineKeyboardMarkup)
        ]
        return self.session.messages[(chat_id, max(mids))] if mids else None

    def last_answers(self, count: int = 1) -> list[dict]:
        answers = [req[1] for req in self.session.requests if req[0] == 'answerCallbackQuery']
        return answers[-count:]

    def find_button(self, chat_id: int, substring: str, *, message: Message | None = None) -> str:
        msg = message or self.latest_inline_message(chat_id)
        assert msg is not None and msg.reply_markup is not None, f'No inline markup for chat {chat_id}'
        buttons = [btn for row in msg.reply_markup.inline_keyboard for btn in row]
        for btn in buttons:
            if btn.callback_data and substring.lower() in btn.text.lower():
                return btn.callback_data
        raise AssertionError(f'Button matching {substring!r} not found in {[b.text for b in buttons]}')

    def button_callbacks(self, chat_id: int, *, message: Message | None = None) -> list[str]:
        msg = message or self.latest_inline_message(chat_id)
        if not msg or not isinstance(msg.reply_markup, InlineKeyboardMarkup):
            return []
        return [btn.callback_data for row in msg.reply_markup.inline_keyboard for btn in row if btn.callback_data]

    def button_urls(self, chat_id: int, *, message: Message | None = None) -> list[str]:
        msg = message or self.latest_inline_message(chat_id)
        if not msg or not isinstance(msg.reply_markup, InlineKeyboardMarkup):
            return []
        return [btn.url for row in msg.reply_markup.inline_keyboard for btn in row if btn.url]


def make_config(db_path: str, *, crypto: bool = True, bank: bool = False) -> Config:
    return Config(
        token=f'{BOT_ID}:ABCDEF_test_token',
        admin_ids=frozenset({ADMIN_ID}),
        db_path=db_path,
        cryptopay_token='cp-secret-token' if crypto else '',
        allow_external_methods=crypto or bank,
        public_base_url='https://shop.example' if bank else '',
        project_2328='proj' if bank else '',
        key_2328='key' if bank else '',
    )


async def seed_hidden_tariff(
    db: Database,
    *,
    title: str = 'Стартовый VIP',
    rub: int = 149,
    stars: int = 120,
    days: int = 7,
    media_id: str = '',
    media_type: str = '',
) -> int:
    def insert(con):
        tid = con.execute(
            """INSERT INTO tariffs(title,description,rub,stars,duration_days,active,channel_ids,media_id,media_type,micro_offer)
               VALUES(?,'Неделя внутри',?,?,?,0,?,?,?,1)""",
            (title, rub, stars, days, str(CHANNEL_ID), media_id, media_type),
        ).lastrowid
        con.execute(
            "INSERT INTO settings(key,value) VALUES('micro_offer_tariff_id',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(tid),),
        )
        return tid

    tid = await db.atomic(insert)
    await db.set_setting('micro_offer_enabled', '1')
    return tid


async def seed_winback_lead(
    db: Database,
    user_id: int,
    *,
    name: str = 'Lead',
    start_days_ago: float = 4.5,
    winback_hours_ago: float | None = 13.0,
    winback_confirmed: bool = True,
    broadcast_opt_out: int = 0,
):
    await db.register(user_id, f'u{user_id}', name, via_start=True)
    await db.execute(
        'UPDATE users SET first_start_at=?, broadcast_opt_out=? WHERE user_id=?',
        (in_seconds(-int(start_days_ago * 86400)), broadcast_opt_out, user_id),
    )
    if winback_hours_ago is not None:
        when = in_seconds(-int(winback_hours_ago * 3600))
        await db.execute(
            """INSERT INTO campaign_touches(user_id,campaign,prepared_at,sent_at)
               VALUES(?,'winback',?,?)""",
            (user_id, when, when if winback_confirmed else None),
        )
        await db.execute('UPDATE users SET winback_push_sent=1 WHERE user_id=?', (user_id,))


class TestMicroOfferMigration(unittest.IsolatedAsyncioTestCase):
    async def test_fresh_init_defaults_idempotency_and_constraints(self):
        with TemporaryDirectory() as td:
            db_path = f'{td}/fresh.sqlite3'
            db = Database(db_path)
            await db.init()
            await db.init()

            cfg = await micro_settings(db)
            self.assertEqual(cfg['enabled'], '0')
            self.assertEqual(cfg['delay_days'], '4')
            self.assertEqual(cfg['window_days'], '2')
            self.assertEqual(cfg['ttl_hours'], '24')
            self.assertEqual(cfg['tariff_id'], '')
            self.assertIn('{title}', cfg['text'])

            with closing(sqlite3.connect(db_path)) as con:
                self.assertEqual(con.execute('PRAGMA foreign_key_check').fetchall(), [])
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute(
                        "INSERT INTO tariffs(title,rub,stars,duration_days,active,micro_offer) VALUES('Bad',149,120,7,1,1)"
                    )
                tid = con.execute(
                    "INSERT INTO tariffs(title,rub,stars,duration_days,active,micro_offer) VALUES('Hidden',149,120,7,0,1)"
                ).lastrowid
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute('UPDATE tariffs SET active=1 WHERE id=?', (tid,))

    async def test_migration_from_pre_v31_schema_preserves_data_and_stays_disabled(self):
        with TemporaryDirectory() as td:
            db_path = f'{td}/legacy.sqlite3'
            with closing(sqlite3.connect(db_path)) as con:
                con.executescript("""
                    PRAGMA user_version = 30;
                    CREATE TABLE users(
                        user_id INTEGER PRIMARY KEY, username TEXT NOT NULL DEFAULT '',
                        name TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, last_seen TEXT NOT NULL,
                        active_promo TEXT NOT NULL DEFAULT '', broadcast_opt_in INTEGER NOT NULL DEFAULT 0,
                        last_viewed_tariff_id INTEGER, last_viewed_at TEXT, view_reminder_sent INTEGER NOT NULL DEFAULT 0,
                        promo_push_sent INTEGER NOT NULL DEFAULT 0, promo_push_code TEXT NOT NULL DEFAULT '',
                        promo_push_sent_at TEXT, last_review_push_at TEXT, first_start_at TEXT,
                        promo_push_retry_at TEXT, review_push_retry_at TEXT, broadcast_opt_out INTEGER NOT NULL DEFAULT 0,
                        menu_revision INTEGER NOT NULL DEFAULT 0, promo_expiry_reminder_sent INTEGER NOT NULL DEFAULT 0,
                        cold_nudge_sent INTEGER NOT NULL DEFAULT 0, winback_push_sent INTEGER NOT NULL DEFAULT 0,
                        view_reminder_sent_at TEXT, is_premium INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE tariffs(
                        id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
                        description TEXT NOT NULL DEFAULT '', rub INTEGER NOT NULL CHECK(rub>=1),
                        stars INTEGER NOT NULL CHECK(stars>=1), duration_days INTEGER NOT NULL DEFAULT 0 CHECK(duration_days>=0),
                        active INTEGER NOT NULL DEFAULT 1, channel_ids TEXT NOT NULL DEFAULT '',
                        media_id TEXT NOT NULL DEFAULT '', media_type TEXT NOT NULL DEFAULT '',
                        delivery_urls TEXT NOT NULL DEFAULT '[]', preview_description TEXT NOT NULL DEFAULT '',
                        tier TEXT NOT NULL DEFAULT '', preview_media_id TEXT NOT NULL DEFAULT '',
                        preview_media_type TEXT NOT NULL DEFAULT '', allow_no_channel INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE settings(
                        key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '',
                        media_id TEXT NOT NULL DEFAULT '', media_type TEXT NOT NULL DEFAULT ''
                    );
                    CREATE TABLE promos(
                        code TEXT PRIMARY KEY, discount INTEGER NOT NULL CHECK(discount>=0),
                        max_uses INTEGER NOT NULL CHECK(max_uses>=0), used INTEGER NOT NULL DEFAULT 0 CHECK(used>=0),
                        enabled INTEGER NOT NULL DEFAULT 1, owner_user_id INTEGER, expires_at TEXT,
                        is_personal INTEGER NOT NULL DEFAULT 0,
                        discount_percent INTEGER NOT NULL DEFAULT 0 CHECK(discount_percent>=0 AND discount_percent<=99)
                    );
                    CREATE TABLE orders(
                        id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, tariff_id INTEGER,
                        title TEXT NOT NULL, amount_rub INTEGER NOT NULL, amount_stars INTEGER NOT NULL,
                        duration_days INTEGER NOT NULL, channels TEXT NOT NULL,
                        promo_code TEXT NOT NULL DEFAULT '', provider TEXT NOT NULL,
                        external_id TEXT NOT NULL DEFAULT '', payment_url TEXT NOT NULL DEFAULT '',
                        charge_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT NOT NULL, expires_at TEXT NOT NULL, paid_at TEXT,
                        notice_sent INTEGER NOT NULL DEFAULT 0, checkout_id TEXT NOT NULL DEFAULT '',
                        checkout_until TEXT, invoice_sent_at TEXT, invoice_sending_at TEXT,
                        refund_requested_at TEXT, notice_retry_at TEXT, reconcile_at TEXT,
                        delivery_urls TEXT NOT NULL DEFAULT '[]', greeting_event_id TEXT,
                        order_kind TEXT NOT NULL DEFAULT 'tariff', whale_alert_sent INTEGER NOT NULL DEFAULT 0,
                        cart_reminder_sent INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE purchases(
                        id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL UNIQUE,
                        user_id INTEGER NOT NULL, tariff_id INTEGER NOT NULL,
                        title TEXT NOT NULL, started_at TEXT NOT NULL, expires_at TEXT,
                        expiry_notice_sent INTEGER NOT NULL DEFAULT 0, revoked_by_admin INTEGER NOT NULL DEFAULT 0,
                        post_join_upsell_sent INTEGER NOT NULL DEFAULT 0, pre_expiry_upsell_sent INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE campaign_touches(
                        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                        campaign TEXT NOT NULL, prepared_at TEXT NOT NULL, sent_at TEXT, clicked_at TEXT
                    );
                    CREATE TABLE campaign_orders(
                        order_id TEXT PRIMARY KEY, touch_id INTEGER NOT NULL REFERENCES campaign_touches(id),
                        clicked_at TEXT NOT NULL
                    );
                    INSERT INTO users(user_id, username, name, created_at, last_seen, first_start_at)
                    VALUES(11, 'alex', 'Alex', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
                    INSERT INTO tariffs(id, title, description, rub, stars, duration_days, active, channel_ids)
                    VALUES(1, 'Existing VIP', 'Old desc', 590, 300, 30, 1, '-1001');
                    INSERT INTO settings(key, value) VALUES('project_name', 'LegacyClub');
                    INSERT INTO orders(id, user_id, tariff_id, title, amount_rub, amount_stars, duration_days, channels,
                                       provider, status, created_at, expires_at, paid_at)
                    VALUES('ord-1', 11, 1, 'Existing VIP', 590, 300, 30, '-1001',
                           'stars', 'paid', '2026-01-01T00:00:00+00:00', '2026-01-02T00:00:00+00:00', '2026-01-01T00:05:00+00:00');
                    INSERT INTO purchases(id, order_id, user_id, tariff_id, title, started_at, expires_at, revoked_by_admin)
                    VALUES(1, 'ord-1', 11, 1, 'Existing VIP', '2026-01-01T00:05:00+00:00', '2026-01-31T00:05:00+00:00', 0);
                """)
                con.commit()

            db = Database(db_path)
            await db.init()
            await db.init()

            self.assertEqual((await db.setting('project_name'))['value'], 'LegacyClub')
            self.assertEqual((await db.setting('micro_offer_enabled'))['value'], '0')
            self.assertEqual(DEFAULT_SETTINGS['micro_offer_enabled'], '0')
            tariff = await db.read('SELECT title,rub,stars,active,micro_offer FROM tariffs WHERE id=1')
            self.assertEqual((tariff['title'], tariff['rub'], tariff['stars'], tariff['active'], tariff['micro_offer']),
                             ('Existing VIP', 590, 300, 1, 0))
            order = await db.read("SELECT status,order_kind FROM orders WHERE id='ord-1'")
            self.assertEqual((order['status'], order['order_kind']), ('paid', 'tariff'))
            purchase = await db.read('SELECT revoked_by_admin,title FROM purchases WHERE id=1')
            self.assertEqual((purchase['revoked_by_admin'], purchase['title']), (0, 'Existing VIP'))

            with closing(sqlite3.connect(db_path)) as con:
                self.assertEqual(con.execute('PRAGMA foreign_key_check').fetchall(), [])
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute(
                        "INSERT INTO tariffs(title,rub,stars,duration_days,active,micro_offer) VALUES('Pub',149,120,7,1,1)"
                    )


class TestMicroOfferAdminDispatcher(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = f'{self.tmp.name}/admin.sqlite3'
        self.db = Database(self.db_path)
        await self.db.init()
        self.shop = Shop(self.db)
        self.config = make_config(self.db_path, crypto=True, bank=True)
        self.app = DispatcherHarness(self.db, self.shop, self.config)

    async def asyncTearDown(self):
        await self.app.close()

    async def test_admin_lifecycle_validation_preview_and_catalog_isolation(self):
        self.assertEqual(AUDIT_ACTIONS.get('micro_offer_create'), 'Создание скрытого микрооффера')
        self.assertEqual(AUDIT_ACTIONS.get('micro_offer_enabled'), 'Переключение скрытого микрооффера')
        self.assertEqual(AUDIT_ACTIONS.get('micro_offer_edit'), 'Настройка скрытого микрооффера')

        await self.db.register(ADMIN_ID, 'admin', 'Admin', via_start=True)
        await self.db.register(501, 'buyer', 'Buyer', via_start=True)

        await self.app.send_text(ADMIN_ID, '/admin', name='Admin')
        micro_btn = self.app.find_button(ADMIN_ID, 'Скрытый микрооффер')
        self.assertEqual(micro_btn, 'adm:micro')

        await self.app.click(ADMIN_ID, micro_btn)
        create_btn = self.app.find_button(ADMIN_ID, 'Создать')
        await self.app.click(ADMIN_ID, create_btn)

        tid = int((await self.db.setting('micro_offer_tariff_id'))['value'])
        tariff = await self.shop.get_tariff(tid)
        self.assertIsNotNone(tariff)
        self.assertEqual((tariff['stars'], tariff['rub'], tariff['duration_days'], tariff['active'], tariff['micro_offer']),
                         (120, 149, 7, 0, 1))
        self.assertEqual((await self.db.setting('micro_offer_enabled'))['value'], '0')

        # Enabling without configured delivery must be rejected.
        toggle_btn = self.app.find_button(ADMIN_ID, 'Включить')
        await self.app.click(ADMIN_ID, toggle_btn)
        self.assertEqual((await self.db.setting('micro_offer_enabled'))['value'], '0')
        self.assertTrue(self.app.last_answers()[0].get('show_alert'))

        # Edit schedule and text via adm:micro.
        await self.app.click(ADMIN_ID, self.app.find_button(ADMIN_ID, 'Отправлять через'))
        await self.app.send_photo(ADMIN_ID, 'bad_non_text')
        self.assertIn('Пришлите значение текстом', self.app.latest_message(ADMIN_ID).text)
        await self.app.send_text(ADMIN_ID, '5')

        await self.app.click(ADMIN_ID, self.app.find_button(ADMIN_ID, 'Окно отправки'))
        await self.app.send_text(ADMIN_ID, '3')
        await self.app.click(ADMIN_ID, self.app.find_button(ADMIN_ID, 'Предложение действует'))
        await self.app.send_text(ADMIN_ID, '48')
        await self.app.click(ADMIN_ID, self.app.find_button(ADMIN_ID, 'Текст'))
        await self.app.send_text(ADMIN_ID, '<b>{title}</b> для {name}\n{description}\n{price} · {hours} ч.')

        # Open hidden tariff card: no publish button allowed!
        await self.app.click(ADMIN_ID, f'adm:t:{tid}')
        card_cbs = self.app.button_callbacks(ADMIN_ID)
        self.assertFalse(any(cb_data.startswith(f'adm:tset:{tid}:') for cb_data in card_cbs))

        # Direct publish / tier cycle attempts must fail cleanly.
        await self.app.click(ADMIN_ID, f'adm:tset:{tid}:1')
        self.assertEqual((await self.shop.get_tariff(tid))['active'], 0)
        self.assertIn('Микрооффер отправляется только персонально', self.app.latest_inline_message(ADMIN_ID).text)
        self.assertFalse(any(c.startswith(f'adm:tset:{tid}:') for c in self.app.button_callbacks(ADMIN_ID)))
        await self.app.click(ADMIN_ID, f'adm:ttier:{tid}')
        self.assertTrue(self.app.last_answers()[0].get('show_alert'))

        # Edit both prices, duration, title, description, cover photo, and channel delivery.
        await self.app.click(ADMIN_ID, self.app.find_button(ADMIN_ID, 'Stars'))
        await self.app.send_text(ADMIN_ID, '150')
        await self.app.click(ADMIN_ID, self.app.find_button(ADMIN_ID, '₽'))
        await self.app.send_text(ADMIN_ID, '199')
        await self.app.click(ADMIN_ID, self.app.find_button(ADMIN_ID, 'Срок'))
        await self.app.send_text(ADMIN_ID, '10')
        await self.app.click(ADMIN_ID, self.app.find_button(ADMIN_ID, 'Название'))
        await self.app.send_text(ADMIN_ID, 'Супердоступ')
        await self.app.click(ADMIN_ID, self.app.find_button(ADMIN_ID, 'Описание'))
        await self.app.send_text(ADMIN_ID, 'Закрытый клуб на 10 дней.')
        await self.app.click(ADMIN_ID, self.app.find_button(ADMIN_ID, 'Медиа карточки'))
        await self.app.send_photo(ADMIN_ID, 'micro_cover_id')
        await self.app.click(ADMIN_ID, self.app.find_button(ADMIN_ID, 'Настроить выдачу'))
        await self.app.send_text(ADMIN_ID, '', forward_channel_id=CHANNEL_ID)

        updated = await self.shop.get_tariff(tid)
        self.assertEqual((updated['stars'], updated['rub'], updated['duration_days'], updated['title']),
                         (150, 199, 10, 'Супердоступ'))
        self.assertEqual((updated['channel_ids'], updated['media_type'], updated['media_id'], updated['active']),
                         (str(CHANNEL_ID), 'photo', 'micro_cover_id', 0))

        # Return to adm:micro and enable + preview.
        await self.app.click(ADMIN_ID, 'adm:micro')
        await self.app.click(ADMIN_ID, self.app.find_button(ADMIN_ID, 'Включить'))
        self.assertEqual((await self.db.setting('micro_offer_enabled'))['value'], '1')
        screen_text = self.app.latest_inline_message(ADMIN_ID).text
        self.assertIn('Отправлено: 0 · Открыли: 0 · Оплатили: 0', screen_text)

        req_before = len(self.app.session.requests)
        await self.app.click(ADMIN_ID, self.app.find_button(ADMIN_ID, 'Предпросмотр'))
        preview_photos = [p for api, p, _ in self.app.session.requests[req_before:] if api == 'sendPhoto']
        self.assertEqual(len(preview_photos), 1)
        self.assertEqual(preview_photos[0]['photo'], 'micro_cover_id')
        self.assertIn('Супердоступ', preview_photos[0]['caption'])
        self.assertIn('150 ⭐ или 199 ₽ через CryptoBot', preview_photos[0]['caption'])
        self.assertIn('48 ч.', preview_photos[0]['caption'])

        # Hidden tariff stays invisible in catalog & rejected by standard tariff/checkout routes.
        await self.app.send_text(501, '/start', name='Buyer')
        await self.app.click(501, 'catalog')
        self.assertNotIn(f'tariff:{tid}', self.app.button_callbacks(501))

        for bad_cb in (f'tariff:{tid}', f'preview:{tid}', f'pay_options:{tid}', f'ext_pay:cryptopay:{tid}'):
            await self.app.click(501, bad_cb)
            ans = self.app.last_answers()[0]
            self.assertTrue(ans.get('show_alert'), f'{bad_cb} should reject hidden tariff')
        orders = await self.db.read('SELECT COUNT(*) AS n FROM orders WHERE user_id=501')
        self.assertEqual(orders['n'], 0)


class TestMicroOfferDispatchAndEligibility(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = f'{self.tmp.name}/dispatch.sqlite3'
        self.db = Database(self.db_path)
        await self.db.init()
        self.shop = Shop(self.db)
        self.session = OfflineTelegram()
        self.config = make_config(self.db_path, crypto=True, bank=True)
        self.bot = Bot(token=self.config.token, session=self.session, default=DefaultBotProperties(parse_mode='HTML'))
        self.payments = Payments(self.config, self.shop)
        self.tid = await seed_hidden_tariff(self.db, media_id='cover_1', media_type='photo')

    async def asyncTearDown(self):
        await self.bot.session.close()

    async def test_eligibility_exclusions_and_opt_out_inapplicability(self):
        # Eligible: normal lead & legacy broadcast_opt_out=1 lead (policy ignores broadcast_opt_out).
        await seed_winback_lead(self.db, 1001, name='Eligible', start_days_ago=4.5, winback_hours_ago=13)
        await seed_winback_lead(self.db, 1002, name='OptOutLead', start_days_ago=5.0, winback_hours_ago=20, broadcast_opt_out=1)

        # Excluded leads:
        await seed_winback_lead(self.db, 2001, name='NoWinback', start_days_ago=4.5, winback_hours_ago=None)
        await seed_winback_lead(self.db, 2002, name='UnconfirmedWB', start_days_ago=4.5, winback_hours_ago=15, winback_confirmed=False)
        await seed_winback_lead(self.db, 2003, name='RecentWB', start_days_ago=4.5, winback_hours_ago=6)
        await seed_winback_lead(self.db, 2004, name='EarlyStart', start_days_ago=3.2, winback_hours_ago=14)
        await seed_winback_lead(self.db, 2005, name='LateStart', start_days_ago=6.5, winback_hours_ago=14)
        await seed_winback_lead(self.db, 2006, name='PaidUser', start_days_ago=4.5, winback_hours_ago=14)
        await self.db.execute(
            """INSERT INTO orders(id,user_id,tariff_id,title,amount_rub,amount_stars,duration_days,channels,
                                  provider,status,created_at,expires_at,paid_at)
               VALUES('paid-2006',2006,?,'VIP',149,120,7,'-100','stars','paid',?,?,?)""",
            (self.tid, in_seconds(-3600), in_seconds(3600), in_seconds(-1800)),
        )
        await seed_winback_lead(self.db, 2007, name='WinPromo', start_days_ago=4.5, winback_hours_ago=14)
        await self.db.execute(
            """INSERT INTO promos(code,discount,discount_percent,enabled,max_uses,used,expires_at)
               VALUES('WIN2007',0,15,1,1,0,?)""",
            (in_seconds(7200),),
        )
        await self.db.execute("UPDATE users SET promo_push_code='WIN2007' WHERE user_id=2007")
        await seed_winback_lead(self.db, 2008, name='ActiveWinPromo', start_days_ago=4.5, winback_hours_ago=14)
        await self.db.execute(
            """INSERT INTO promos(code,discount,discount_percent,enabled,max_uses,used,expires_at)
               VALUES('WIN2008',0,20,1,1,0,?)""",
            (in_seconds(7200),),
        )
        await self.db.execute("UPDATE users SET active_promo='WIN2008' WHERE user_id=2008")
        await seed_winback_lead(self.db, 2009, name='OpenStars', start_days_ago=4.5, winback_hours_ago=14)
        await self.db.execute(
            """INSERT INTO orders(id,user_id,tariff_id,title,amount_rub,amount_stars,duration_days,channels,
                                  provider,status,checkout_id,checkout_until,created_at,expires_at)
               VALUES('open-2009',2009,?,'VIP',149,120,7,'-100','stars','pending','chk1',?,?,?)""",
            (self.tid, in_seconds(900), in_seconds(-60), in_seconds(3600)),
        )
        await seed_winback_lead(self.db, 2010, name='OpenCrypto', start_days_ago=4.5, winback_hours_ago=14)
        await self.db.execute(
            """INSERT INTO orders(id,user_id,tariff_id,title,amount_rub,amount_stars,duration_days,channels,
                                  provider,status,external_id,payment_url,created_at,expires_at)
               VALUES('open-2010',2010,?,'VIP',149,120,7,'-100','cryptopay','pending','inv-1','https://pay',?,?)""",
            (self.tid, in_seconds(-60), in_seconds(1800)),
        )
        await seed_winback_lead(self.db, 2011, name='CooldownLead', start_days_ago=4.5, winback_hours_ago=48)
        recent = in_seconds(-600)
        await self.db.execute(
            "INSERT INTO campaign_touches(user_id,campaign,prepared_at,sent_at) VALUES(2011,'view_reminder',?,?)",
            (recent, recent),
        )

        # dispatch_marketing forwards payments so CryptoBot text is included when enabled.
        await dispatch_marketing(self.bot, self.db, self.shop, self.payments)
        sent_rows = await self.db.read('SELECT user_id FROM micro_offers ORDER BY user_id', many=True)
        self.assertEqual([row['user_id'] for row in sent_rows], [1001, 1002])

        # Sequential second run sends nothing.
        self.assertEqual(await dispatch_micro_offers(self.bot, self.db, payments=self.payments), 0)

        pushes = [(p, m) for api, p, m in self.session.requests if api == 'sendPhoto']
        self.assertEqual(sorted(int(p['chat_id']) for p, _ in pushes), [1001, 1002])
        for payload, method in pushes:
            self.assertIn('CryptoBot', payload['caption'])
            callbacks = [b.callback_data for row in method.reply_markup.inline_keyboard for b in row if b.callback_data]
            self.assertEqual(len(callbacks), 1)
            self.assertRegex(callbacks[0], r'^micro:buy:\d+$')

    async def test_concurrent_workers_send_at_most_once_per_user(self):
        await seed_winback_lead(self.db, 3001, name='RaceLead', start_days_ago=4.5, winback_hours_ago=13)
        db_two = Database(self.db_path)
        s1 = OfflineTelegram()
        s2 = OfflineTelegram()
        b1 = Bot(token=self.config.token, session=s1, default=DefaultBotProperties(parse_mode='HTML'))
        b2 = Bot(token=self.config.token, session=s2, default=DefaultBotProperties(parse_mode='HTML'))
        try:
            r1, r2 = await asyncio.gather(
                dispatch_micro_offers(b1, self.db, payments=self.payments),
                dispatch_micro_offers(b2, db_two, payments=self.payments),
            )
            self.assertEqual(r1 + r2, 1)
            rows = await self.db.read('SELECT COUNT(*) AS n FROM micro_offers WHERE user_id=3001')
            self.assertEqual(rows['n'], 1)
            touches = await self.db.read("SELECT COUNT(*) AS n FROM campaign_touches WHERE user_id=3001 AND campaign='micro_offer'")
            self.assertEqual(touches['n'], 1)
        finally:
            await b1.session.close()
            await b2.session.close()


class TestMicroOfferPaymentFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = f'{self.tmp.name}/pay.sqlite3'
        self.db = Database(self.db_path)
        await self.db.init()
        self.shop = Shop(self.db)
        await self.db.execute('UPDATE tariffs SET channel_ids=? WHERE id=2', (str(CHANNEL_ID),))
        self.tid = await seed_hidden_tariff(self.db, title='Скрытый оффер')

    async def test_stars_end_to_end_and_join_request_and_foreign_user(self):
        app = DispatcherHarness(
            self.db, self.shop, make_config(self.db_path, crypto=False, bank=True), bank_adapter=FakeBankAdapter(),
        )
        try:
            await seed_winback_lead(self.db, 4001, name='StarsBuyer')
            await seed_winback_lead(self.db, 4002, name='Thief')
            self.assertEqual(await dispatch_micro_offers(app.bot, self.db, payments=app.payments), 2)

            buy_cb = [c for c in app.button_callbacks(4001) if c.startswith('micro:buy:')][0]

            # Forwarded button clicked by another Telegram user must fail.
            await app.click(4002, buy_cb)
            self.assertTrue(app.last_answers()[0].get('show_alert'))

            # Admin changes tariff prices and channel after dispatch; recipient keeps snapshot terms.
            await self.db.execute("UPDATE tariffs SET stars=999, rub=999, duration_days=30, channel_ids='-100999' WHERE id=?", (self.tid,))

            req_b = len(app.session.requests)
            await app.click(4001, buy_cb)
            # With CryptoBot disabled (and Bank adapter active!), only Stars link appears, never Crypto or Bank/SBP!
            screen_cbs = app.button_callbacks(4001)
            screen_urls = app.button_urls(4001)
            self.assertTrue(any('$mock_stars_invoice_' in u for u in screen_urls))
            self.assertFalse(any(c.startswith('micro:crypto:') or 'yookassa' in c or 'ext_pay' in c for c in screen_cbs))

            # Repeat click reuses existing open checkout order.
            await app.click(4001, buy_cb)
            inv_reqs = [p for api, p, _ in app.session.requests[req_b:] if api == 'createInvoiceLink']
            self.assertEqual(inv_reqs[0]['prices'][0]['amount'], 120)
            payload = inv_reqs[0]['payload']
            order = await self.shop.order(payload.removeprefix('order:'))
            self.assertEqual((order['order_kind'], order['amount_stars'], order['duration_days'], order['channels']),
                             ('micro_offer', 120, 7, json.dumps([CHANNEL_ID])))
            orders = await self.db.read("SELECT COUNT(*) AS n FROM orders WHERE user_id=4001 AND order_kind='micro_offer'")
            self.assertEqual(orders['n'], 1)

            # Pre-checkout -> successful_payment -> channel invite + join request approved.
            pcq = await app.send_pre_checkout(4001, payload, 120)
            self.assertTrue(pcq.get('ok'))
            await app.send_successful_payment(4001, payload, 120, charge_id='chg-4001')

            purchase = await self.db.read('SELECT * FROM purchases WHERE user_id=4001')
            self.assertIsNotNone(purchase)
            self.assertEqual((purchase['order_id'], purchase['revoked_by_admin']), (order['id'], 0))
            invites = [p for api, p, _ in app.session.requests if api == 'createChatInviteLink']
            self.assertEqual(len(invites), 1)
            await app.send_join_request(4001, CHANNEL_ID, 'https://t.me/+invite_1')
            approves = [p for api, p, _ in app.session.requests if api == 'approveChatJoinRequest']
            self.assertEqual(len(approves), 1)
            self.assertEqual(int(approves[0]['user_id']), 4001)
        finally:
            await app.close()

    async def test_cryptobot_end_to_end_reconcile_and_attribution_preservation(self):
        app = DispatcherHarness(
            self.db, self.shop, make_config(self.db_path, crypto=True, bank=True), bank_adapter=FakeBankAdapter(),
        )
        try:
            await seed_winback_lead(self.db, 4101, name='CryptoBuyer')
            self.assertEqual(await dispatch_micro_offers(app.bot, self.db, payments=app.payments), 1)
            buy_cb = [c for c in app.button_callbacks(4101) if c.startswith('micro:buy:')][0]
            touch_id = int(buy_cb.split(':')[2])

            # Opening micro:buy with CryptoBot + Bank adapter enabled shows CryptoBot button, NEVER Card/SBP!
            await app.click(4101, buy_cb)
            checkout_cbs = app.button_callbacks(4101)
            crypto_cb = f'micro:crypto:{touch_id}'
            self.assertIn(crypto_cb, checkout_cbs)
            self.assertFalse(any('ext_pay' in c or 'yookassa' in c for c in checkout_cbs))

            # Seed another newer clicked touch to ensure attribute_campaign_order does NOT steal attribution.
            newer = in_seconds(0)
            await self.db.execute(
                "INSERT INTO campaign_touches(user_id,campaign,prepared_at,sent_at,clicked_at) VALUES(4101,'promo',?,?,?)",
                (newer, newer, newer),
            )

            # Price edited after send -> invoice still uses snapshot rub=149.
            await self.db.execute('UPDATE tariffs SET rub=555, stars=555 WHERE id=?', (self.tid,))

            create_mock = AsyncMock(return_value=('cp-inv-4101', 'https://t.me/CryptoBot?start=cp4101'))
            fetch_mock = AsyncMock(return_value={'invoice_id': 'cp-inv-4101', 'status': 'active', 'payload': ''})
            with patch.object(app.payments.crypto, 'create', create_mock), \
                 patch.object(app.payments.crypto, 'fetch_invoice', fetch_mock):
                await app.click(4101, crypto_cb)
                await app.click(4101, crypto_cb)  # Repeat click reuses existing open invoice.

            self.assertEqual(create_mock.await_count, 1)
            created_order_arg = create_mock.await_args.args[0]
            self.assertEqual((created_order_arg['amount_rub'], created_order_arg['order_kind']), (149, 'micro_offer'))
            self.assertFalse(any('yookassa' in c or 'ext_pay' in c for c in app.button_callbacks(4101)))

            order = await self.db.read("SELECT * FROM orders WHERE user_id=4101 AND order_kind='micro_offer' AND provider='cryptopay'")
            self.assertEqual(order['external_id'], 'cp-inv-4101')
            mapped = await self.db.read('SELECT touch_id FROM campaign_orders WHERE order_id=?', (order['id'],))
            self.assertEqual(mapped['touch_id'], touch_id)
            await attribute_campaign_order(self.db, order['id'])
            mapped_after = await self.db.read('SELECT touch_id FROM campaign_orders WHERE order_id=?', (order['id'],))
            self.assertEqual(mapped_after['touch_id'], touch_id)

            paid_inv = {'invoice_id': 'cp-inv-4101', 'status': 'paid', 'paid_amount': '149', 'paid_at': now(), 'payload': order['id']}
            with patch.object(app.payments.crypto, 'invoices', AsyncMock(return_value=[paid_inv])), \
                 patch.object(app.payments.crypto, 'fetch_invoice', AsyncMock(return_value=paid_inv)):
                await reconcile_external(app.config, self.db, app.payments)

            self.assertEqual((await self.shop.order(order['id']))['status'], 'paid')
            purchase = await self.db.read('SELECT * FROM purchases WHERE order_id=?', (order['id'],))
            self.assertEqual((purchase['user_id'], purchase['revoked_by_admin']), (4101, 0))
        finally:
            await app.close()

    async def test_expired_prior_purchase_and_disabled_guards(self):
        app = DispatcherHarness(self.db, self.shop, make_config(self.db_path, crypto=True))
        try:
            await seed_winback_lead(self.db, 4201, name='ExpiredLead')
            await seed_winback_lead(self.db, 4202, name='RegularBuyer')
            await seed_winback_lead(self.db, 4203, name='DisabledLead')
            self.assertEqual(await dispatch_micro_offers(app.bot, self.db, payments=app.payments), 3)

            # Expired micro-offer cannot be bought or authorized.
            t_exp = (await self.db.read('SELECT touch_id FROM micro_offers WHERE user_id=4201'))['touch_id']
            await self.db.execute('UPDATE micro_offers SET expires_at=? WHERE user_id=4201', (in_seconds(-10),))
            await app.click(4201, f'micro:buy:{t_exp}')
            self.assertTrue(app.last_answers()[0].get('show_alert'))
            with self.assertRaises(ShopError):
                await self.shop.create_micro_order(4201, t_exp, 'stars')

            # User buys a normal catalog tariff BEFORE opening micro-offer -> micro-offer rejected.
            t_buy = (await self.db.read('SELECT touch_id FROM micro_offers WHERE user_id=4202'))['touch_id']
            reg_order = await self.shop.create_order(4202, 2, 'stars')
            await self.shop.authorize_stars(reg_order['id'], 4202, reg_order['amount_stars'], 'chk-reg')
            await self.shop.settle(reg_order['id'], 'stars', charge_id='chg-reg')
            await app.click(4202, f'micro:buy:{t_buy}')
            self.assertTrue(app.last_answers()[0].get('show_alert'))
            with self.assertRaises(ShopError):
                await self.shop.create_micro_order(4202, t_buy, 'stars')

            # Disabling micro-offer blocks new purchases and unstarted authorizations.
            t_dis = (await self.db.read('SELECT touch_id FROM micro_offers WHERE user_id=4203'))['touch_id']
            pending_micro = await self.shop.create_micro_order(4203, t_dis, 'stars')
            await self.db.set_setting('micro_offer_enabled', '0')
            await app.click(4203, f'micro:crypto:{t_dis}')
            self.assertTrue(app.last_answers()[0].get('show_alert'))
            self.assertFalse(await self.shop.begin_external_invoice(pending_micro['id'], 'cryptopay'))
            self.assertIs(await self.shop.authorize_stars(pending_micro['id'], 4203, 120, 'chk-dis'), False)
        finally:
            await app.close()


class TestMicroOfferFailuresAndCounters(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = f'{self.tmp.name}/fail.sqlite3'
        self.db = Database(self.db_path)
        await self.db.init()
        self.shop = Shop(self.db)
        await seed_hidden_tariff(self.db, title='Скрытый')

    async def test_invalid_cover_falls_back_to_a_single_text_offer(self):
        app = DispatcherHarness(self.db, self.shop, make_config(self.db_path, crypto=True))
        try:
            await seed_winback_lead(self.db, 5101)
            await self.db.execute("UPDATE tariffs SET media_id='invalid',media_type='photo' WHERE micro_offer=1")
            app.session.failures.append(('sendPhoto', TelegramBadRequest(method=NS(__api_method__='sendPhoto'),
                                                                         message='wrong file identifier')))
            self.assertEqual(await dispatch_micro_offers(app.bot, self.db, payments=app.payments), 1)
            self.assertRegex(app.button_callbacks(5101)[0], r'^micro:buy:\d+$')
            self.assertEqual(await dispatch_micro_offers(app.bot, self.db, payments=app.payments), 0)
        finally:
            await app.close()

    async def test_retry_after_ambiguous_failure_duplicate_settle_post_disable_and_counters(self):
        app = DispatcherHarness(self.db, self.shop, make_config(self.db_path, crypto=True))
        try:
            await seed_winback_lead(self.db, 5001, name='RetryLead')
            dummy_method = NS(__api_method__='sendMessage')

            # 1. RetryAfter releases attempt, sets backoff, then succeeds once backoff clears.
            app.session.failures.append(('sendMessage', TelegramRetryAfter(method=dummy_method, message='flood', retry_after=30)))
            self.assertEqual(await dispatch_micro_offers(app.bot, self.db, payments=app.payments), 0)
            self.assertIsNone(await self.db.read('SELECT * FROM micro_offers WHERE user_id=5001'))
            self.assertIsNone(await self.db.read("SELECT * FROM campaign_touches WHERE user_id=5001 AND campaign='micro_offer'"))
            self.assertEqual(await dispatch_micro_offers(app.bot, self.db, payments=app.payments), 0)

            app.db._micro_offer_retry_at = ''
            self.assertEqual(await dispatch_micro_offers(app.bot, self.db, payments=app.payments), 1)

            # 2. Ambiguous network error keeps micro_offers row and personal button valid.
            await seed_winback_lead(self.db, 5002, name='AmbiguousLead')
            app.session.failures.append(('sendMessage', TelegramNetworkError(method=dummy_method, message='timeout')))
            self.assertEqual(await dispatch_micro_offers(app.bot, self.db, payments=app.payments), 0)
            row_5002 = await self.db.read('SELECT * FROM micro_offers WHERE user_id=5002')
            touch_5002 = await self.db.read('SELECT * FROM campaign_touches WHERE id=?', (row_5002['touch_id'],))
            self.assertIsNotNone(row_5002)
            self.assertIsNone(touch_5002['sent_at'])

            req_b = len(app.session.requests)
            await app.click(5002, f"micro:buy:{row_5002['touch_id']}")
            inv_reqs = [p for api, p, _ in app.session.requests[req_b:] if api == 'createInvoiceLink']
            self.assertEqual(len(inv_reqs), 1)
            payload_5002 = inv_reqs[0]['payload']
            order_id_5002 = payload_5002.removeprefix('order:')

            # Pre-checkout succeeded while enabled; disabling afterwards must still settle already-confirmed payments.
            pcq = await app.send_pre_checkout(5002, payload_5002, 120)
            self.assertTrue(pcq.get('ok'))
            await self.db.set_setting('micro_offer_enabled', '0')

            await app.send_successful_payment(5002, payload_5002, 120, charge_id='chg-5002')
            await app.send_successful_payment(5002, payload_5002, 120, charge_id='chg-5002')
            await reconcile_stars(app.bot, self.db, self.shop)
            purchases = await self.db.read('SELECT * FROM purchases WHERE order_id=?', (order_id_5002,), many=True)
            self.assertEqual(len(purchases), 1)
            self.assertIs(await self.shop.settle(order_id_5002, 'stars', charge_id='chg-5002'), False)

            # Already-paid external invoice after disable must also settle via reconcile_external.
            await self.db.set_setting('micro_offer_enabled', '1')
            await seed_winback_lead(self.db, 5003, name='CryptoLateDisable')
            self.assertEqual(await dispatch_micro_offers(app.bot, self.db, payments=app.payments), 1)
            t_5003 = (await self.db.read('SELECT touch_id FROM micro_offers WHERE user_id=5003'))['touch_id']
            with patch.object(app.payments.crypto, 'create', AsyncMock(return_value=('cp-5003', 'https://t.me/cb/5003'))), \
                 patch.object(app.payments.crypto, 'fetch_invoice', AsyncMock(return_value={'invoice_id': 'cp-5003', 'status': 'active'})):
                await app.click(5003, f'micro:crypto:{t_5003}')
            await self.db.set_setting('micro_offer_enabled', '0')
            order_5003 = await self.db.read("SELECT * FROM orders WHERE user_id=5003 AND order_kind='micro_offer'")
            paid_inv = {'invoice_id': 'cp-5003', 'status': 'paid', 'paid_amount': '149', 'paid_at': now(), 'payload': order_5003['id']}
            with patch.object(app.payments.crypto, 'invoices', AsyncMock(return_value=[paid_inv])), \
                 patch.object(app.payments.crypto, 'fetch_invoice', AsyncMock(return_value=paid_inv)):
                await reconcile_external(app.config, self.db, app.payments)
            self.assertEqual((await self.shop.order(order_5003['id']))['status'], 'paid')

            # Admin counters and campaign analytics reflect sent=3 (click confirms ambiguous push), clicked=2, paid=2.
            await self.db.register(ADMIN_ID, 'admin', 'Admin', via_start=True)
            await app.click(ADMIN_ID, 'adm:micro')
            screen_text = app.latest_inline_message(ADMIN_ID).text
            self.assertIn('Отправлено: 3 · Открыли: 2 · Оплатили: 2', screen_text)

            summary = await campaign_summary(self.db, 30)
            micro_row = [r for r in summary if r['campaign'] == 'micro_offer'][0]
            self.assertEqual(
                (micro_row['sent'], micro_row['clicked'], micro_row['buyers'], micro_row['orders'], micro_row['stars'], micro_row['rub']),
                (3, 2, 2, 2, 120, 149),
            )

            await maintain_access(app.bot, self.db, app.access, app.config)

            # 3. Permanent delivery error (blocked bot) cleans up touch/offer and marks user blocked permanently.
            await self.db.set_setting('micro_offer_enabled', '1')
            await seed_winback_lead(self.db, 5004, name='BlockedLead')
            from aiogram.exceptions import TelegramForbiddenError
            from aurora_bot.analytics import PERMANENT_BLOCK_UNTIL
            app.session.failures.append(('sendMessage', TelegramForbiddenError(method=dummy_method, message='Forbidden: bot was blocked by the user')))
            self.assertEqual(await dispatch_micro_offers(app.bot, self.db, payments=app.payments), 0)
            self.assertIsNone(await self.db.read('SELECT * FROM micro_offers WHERE user_id=5004'))
            self.assertIsNone(await self.db.read("SELECT * FROM campaign_touches WHERE user_id=5004 AND campaign='micro_offer'"))
            self.assertEqual((await self.db.read('SELECT promo_push_retry_at FROM users WHERE user_id=5004'))['promo_push_retry_at'], PERMANENT_BLOCK_UNTIL)
        finally:
            await app.close()
