"""Regression tests for transient error resilience, retry-after backoff, and queue isolation."""
from __future__ import annotations

from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import GetChat, GetStarTransactions
from aiogram.types import Chat, ChatJoinRequest, User

from aurora_bot.access import ChannelCheckUnavailable, validate_sale_channels
from aurora_bot.alerts import check_sale_channels_health, format_alert_error, resolve_ops_alert
from aurora_bot.config import Config
from aurora_bot.db import Database, in_seconds
from aurora_bot.greetings import WelcomeDelivery, greet_request
from aurora_bot.handlers_user import _stars_invoice_for_order, process_stars_pre_checkout
from aurora_bot.payments import GatewayUnavailable, Merchant001Adapter
from aurora_bot.service import Shop, ShopError
from aurora_bot.stars_analytics import _sync_lock, stars_sync_retry_remaining
from aurora_bot.workers import reconcile_external, reconcile_stars


def _cfg(admin_ids=(99,)) -> Config:
    return Config(
        token='123456:TESTTOKEN',
        admin_ids=frozenset(admin_ids),
        db_path=':memory:',
        allow_external_methods=True,
        merchant001_token='m001-token',
        public_base_url='https://pay.example',
    )


class _AlertBot:
    def __init__(self):
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs):
        self.sent.append((chat_id, text))


class _FakeResponse:
    def __init__(self, status: int, payload=None, *, headers: dict | None = None, json_error: Exception | None = None):
        self.status = status
        self._payload = payload
        self.headers = headers or {}
        self._json_error = json_error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self, content_type=None):
        if self._json_error is not None:
            raise self._json_error
        return self._payload


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]):
        self.responses = list(responses)
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, url: str, **kwargs):
        self.calls.append((method, url))
        return self.responses.pop(0)


class TransientResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.db_path = f'{self.tmp.name}/test.sqlite3'
        self.db = Database(self.db_path)
        await self.db.init()
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111' WHERE id=1")
        self.shop = Shop(self.db)
        self.cfg = _cfg()
        await self.db.register(1001, 'alice', 'Alice', via_start=True)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def test_format_alert_error_cleans_retry_after_and_background_url(self):
        retry_exc = TelegramRetryAfter(
            method=GetStarTransactions(),
            message='Flood control exceeded. Retry in 8 seconds.',
            retry_after=8,
        )
        self.assertEqual(format_alert_error(retry_exc), 'Лимит запросов Telegram, повтор через 8 с')
        raw = (
            'Telegram server says - Flood control exceeded.\n'
            '(background on this error at: https://core.telegram.org/bots/faq)'
        )
        self.assertEqual(format_alert_error(raw), 'Telegram server says - Flood control exceeded.')
        long_text = 'x' * 50
        formatted = format_alert_error(long_text, max_len=20)
        self.assertEqual(len(formatted), 20)
        self.assertTrue(formatted.endswith('…'))
        secret = 'https://api.telegram.org/bot123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456/getStarTransactions failed'
        redacted = format_alert_error(secret)
        self.assertNotIn('ABCDEFGHIJKLMNOPQRSTUVWXYZ123456', redacted)
        self.assertIn('123456:••••', redacted)

    async def test_validate_sale_channels_distinguishes_transient_and_prefers_real_error(self):
        timeout_bot = SimpleNamespace(
            id=777,
            get_chat=AsyncMock(side_effect=TimeoutError()),
            get_chat_member=AsyncMock(side_effect=TimeoutError()),
        )
        with self.assertRaises(ChannelCheckUnavailable):
            await validate_sale_channels(timeout_bot, [-100111], force=True)

        flood = TelegramRetryAfter(method=GetChat(chat_id=-100112), message='flood', retry_after=5)
        flood_bot = SimpleNamespace(
            id=777,
            get_chat=AsyncMock(side_effect=flood),
            get_chat_member=AsyncMock(side_effect=flood),
        )
        with self.assertRaises(ChannelCheckUnavailable) as ctx:
            await validate_sale_channels(flood_bot, [-100112], force=True)
        self.assertEqual(ctx.exception.retry_after, 5)

        bad_req = TelegramBadRequest(method=GetChat(chat_id=-100222), message='chat not found')

        async def mixed_get_chat(chat_id, **kwargs):
            if chat_id == -100111:
                raise TelegramNetworkError(method=GetChat(chat_id=chat_id), message='timeout')
            raise bad_req

        mixed_bot = SimpleNamespace(
            id=777,
            get_chat=AsyncMock(side_effect=mixed_get_chat),
            get_chat_member=AsyncMock(return_value=SimpleNamespace(
                status='administrator', can_invite_users=True, can_restrict_members=True,
            )),
        )
        with self.assertRaises(ShopError) as mixed_ctx:
            await validate_sale_channels(mixed_bot, [-100111, -100222], force=True)
        self.assertNotIsInstance(mixed_ctx.exception, ChannelCheckUnavailable)

    async def test_channel_health_retries_transient_blip_and_alerts_on_second_check(self):
        await self.db.execute('UPDATE tariffs SET active=0')
        await self.db.execute(
            "UPDATE tariffs SET active=1, title='⚡️ Пробный доступ · АРХИВ ТИКТОК [7 дней]', channel_ids='-100555' WHERE id=1"
        )
        bot = _AlertBot()
        transient = ChannelCheckUnavailable('Временно не удалось проверить канал -100555 из-за сбоя связи с Telegram.')

        with patch('aurora_bot.alerts.asyncio.sleep', new_callable=AsyncMock):
            # Recovers on immediate retry -> no alert.
            with patch('aurora_bot.access.validate_sale_channels', side_effect=[transient, None]):
                self.assertEqual(await check_sale_channels_health(bot, self.db, self.cfg), 0)
            self.assertEqual(bot.sent, [])

            # First full failed tick -> suppressed; second consecutive failed tick -> honest transient alert.
            with patch('aurora_bot.access.validate_sale_channels', side_effect=transient):
                self.assertEqual(await check_sale_channels_health(bot, self.db, self.cfg), 1)
                self.assertEqual(bot.sent, [])
                self.assertEqual(await check_sale_channels_health(bot, self.db, self.cfg), 1)
                self.assertEqual(len(bot.sent), 1)
                self.assertIn('Не удаётся проверить канал продаж', bot.sent[0][1])
                self.assertIn('[7 дней]', bot.sent[0][1])
                self.assertNotIn('Проверьте ID и доступ бота', bot.sent[0][1])

            # Recovery resolves alert and resets transient streak.
            with patch('aurora_bot.access.validate_sale_channels', new_callable=AsyncMock):
                self.assertEqual(await check_sale_channels_health(bot, self.db, self.cfg), 0)
            with patch('aurora_bot.access.validate_sale_channels', side_effect=transient):
                self.assertEqual(await check_sale_channels_health(bot, self.db, self.cfg), 1)
                self.assertEqual(len(bot.sent), 1)

            # Long Retry-After (>10s) skips immediate inline retry and stops hammering remaining channels.
            await self.db.execute("UPDATE tariffs SET active=1, channel_ids='-100555,-100556' WHERE id=1")
            long_flood = ChannelCheckUnavailable('flood', retry_after=30)
            with patch('aurora_bot.access.validate_sale_channels', side_effect=long_flood) as check_mock, \
                 patch('aurora_bot.alerts.asyncio.sleep', new_callable=AsyncMock) as sleep_mock:
                await check_sale_channels_health(bot, self.db, self.cfg)
                self.assertEqual(check_mock.await_count, 1)
                sleep_mock.assert_not_awaited()

    async def test_transient_channel_check_does_not_fail_order_or_alert(self):
        order = await self.shop.create_order(1001, 1, 'stars')
        bot = _AlertBot()
        transient = ChannelCheckUnavailable('Временно не удалось проверить канал -100111.')
        with patch('aurora_bot.handlers_user.validate_sale_channels', side_effect=transient):
            with self.assertRaises(ChannelCheckUnavailable):
                await _stars_invoice_for_order(bot, self.shop, self.db, order, config=self.cfg)
        refreshed = await self.shop.order(order['id'])
        self.assertEqual(refreshed['status'], 'pending')
        self.assertIsNone(refreshed['invoice_failure_at'])
        self.assertIsNone(refreshed['invoice_rejected_at'])
        self.assertEqual(bot.sent, [])

        query = SimpleNamespace(
            id='pq-transient', currency='XTR', invoice_payload=order['id'],
            from_user=SimpleNamespace(id=1001), total_amount=order['amount_stars'],
            answer=AsyncMock(return_value=True),
        )
        with patch('aurora_bot.handlers_user.validate_sale_channels', side_effect=transient):
            await process_stars_pre_checkout(query, self.shop, bot, payment_bot_id=0, config=self.cfg)
        self.assertFalse(query.answer.await_args.kwargs['ok'])
        self.assertIn('Временно не удалось проверить канал', query.answer.await_args.kwargs['error_message'])
        self.assertEqual(bot.sent, [])

    async def test_reconcile_stars_respects_retry_after_lock_and_transient_threshold(self):
        bot = _AlertBot()
        retry_exc = TelegramRetryAfter(method=GetStarTransactions(), message='Too Many Requests', retry_after=8)

        # Transient flood control suppresses first 2 failures, sets backoff, alerts on 3rd.
        with patch('aurora_bot.workers.reconcile_star_page', side_effect=retry_exc):
            with self.assertRaises(TelegramRetryAfter):
                await reconcile_stars(bot, self.db, self.shop, stars_receivers=None, config=self.cfg)
            self.assertEqual(bot.sent, [])
            self.assertGreater(stars_sync_retry_remaining(self.db, 0), 0)

            # While backoff is active, reconcile_stars skips without hitting Telegram again.
            self.db._stars_sync_retry_after[0] = 0.0
            with self.assertRaises(TelegramRetryAfter):
                await reconcile_stars(bot, self.db, self.shop, stars_receivers=None, config=self.cfg)
            self.assertEqual(bot.sent, [])

            self.db._stars_sync_retry_after[0] = 0.0
            with self.assertRaises(TelegramRetryAfter):
                await reconcile_stars(bot, self.db, self.shop, stars_receivers=None, config=self.cfg)
            self.assertEqual(len(bot.sent), 1)
            self.assertIn('Лимит запросов Telegram, повтор через 8 с', bot.sent[0][1])
            self.assertNotIn('background on this error', bot.sent[0][1])

        # Skips cleanly when main bot sync lock is already held by admin manual sync.
        self.db._stars_sync_retry_after[0] = 0.0
        with patch('aurora_bot.workers.reconcile_star_page', new_callable=AsyncMock) as page_mock:
            async with _sync_lock(self.db, 0):
                await reconcile_stars(bot, self.db, self.shop, stars_receivers=None, config=self.cfg)
            page_mock.assert_not_awaited()

        # Successful sync resolves active alert and clears backoff.
        with patch('aurora_bot.workers.reconcile_star_page', new_callable=AsyncMock, return_value=0):
            await reconcile_stars(bot, self.db, self.shop, stars_receivers=None, config=self.cfg)
        self.assertEqual(stars_sync_retry_remaining(self.db, 0), 0.0)
        row = await self.db.read("SELECT resolved_at FROM ops_alerts WHERE alert_key='reconcile:stars:0'")
        self.assertIsNotNone(row['resolved_at'])

    async def test_merchant001_api_retries_idempotent_get_and_parses_retry_after(self):
        adapter = Merchant001Adapter(self.cfg)
        from contextlib import asynccontextmanager

        # GET retries once on 503 and succeeds on 200.
        session_503 = _FakeSession([_FakeResponse(503), _FakeResponse(200, {'id': 'ok'})])

        @asynccontextmanager
        async def fake_http_503(_timeout):
            yield session_503

        with patch('aurora_bot.payments._http_session', fake_http_503), \
             patch('aurora_bot.payments.asyncio.sleep', new_callable=AsyncMock):
            res = await adapter.api('GET', '/v1/transaction/merchant/abc')
        self.assertEqual(res, {'id': 'ok'})
        self.assertEqual(len(session_503.calls), 2)

        # GET retries once on malformed 200 JSON payload.
        session_bad_json = _FakeSession([
            _FakeResponse(200, headers={'Content-Type': 'text/html'}, json_error=ValueError('bad json')),
            _FakeResponse(200, {'id': 'ok-after-html'}),
        ])

        @asynccontextmanager
        async def fake_http_html(_timeout):
            yield session_bad_json

        with patch('aurora_bot.payments._http_session', fake_http_html), \
             patch('aurora_bot.payments.asyncio.sleep', new_callable=AsyncMock):
            res = await adapter.api('GET', '/v1/transaction/merchant/abc')
        self.assertEqual(res, {'id': 'ok-after-html'})
        self.assertEqual(len(session_bad_json.calls), 2)

        # GET on 429 does not immediately retry and preserves Retry-After header.
        session_429 = _FakeSession([_FakeResponse(429, headers={'Retry-After': '45'})])

        @asynccontextmanager
        async def fake_http_429(_timeout):
            yield session_429

        with patch('aurora_bot.payments._http_session', fake_http_429):
            with self.assertRaises(GatewayUnavailable) as ctx:
                await adapter.api('GET', '/v1/transaction/merchant/abc')
        self.assertEqual(ctx.exception.retry_after, 45)
        self.assertEqual(len(session_429.calls), 1)

        # POST never retries on 503.
        session_post = _FakeSession([_FakeResponse(503)])

        @asynccontextmanager
        async def fake_http_post(_timeout):
            yield session_post

        with patch('aurora_bot.payments._http_session', fake_http_post):
            with self.assertRaises(GatewayUnavailable):
                await adapter.api('POST', '/v1/transaction/merchant', payload={'x': 1})
        self.assertEqual(len(session_post.calls), 1)

    async def test_reconcile_external_threshold_batch_resolve_and_expired_backoff(self):
        self.shop.external_providers.add('merchant001')
        order_a = await self.shop.create_order(1001, 1, 'merchant001')
        order_b = await self.shop.create_order(1001, 1, 'merchant001')
        await self.db.execute(
            "UPDATE orders SET external_id='m-1', status='expired', expires_at=?, reconcile_at=NULL WHERE id=?",
            (in_seconds(-3 * 3600), order_a['id']),
        )
        await self.db.execute(
            "UPDATE orders SET external_id='m-2', status='expired', expires_at=?, reconcile_at=NULL WHERE id=?",
            (in_seconds(-3 * 3600), order_b['id']),
        )
        bot = _AlertBot()
        fail_exc = GatewayUnavailable('Merchant001 временно недоступен (HTTP 503)', retry_after=900)
        # 1st batch with 2 failing orders counts as only 1 transient batch failure (no alert!).
        payments = SimpleNamespace(
            crypto=SimpleNamespace(token=''),
            bank_adapters={'merchant001': SimpleNamespace(supports_refunds=False)},
            reconcile=AsyncMock(side_effect=fail_exc),
        )
        await self.db.execute("UPDATE orders SET reconcile_at=NULL WHERE id IN (?,?)", (order_a['id'], order_b['id']))
        await reconcile_external(self.cfg, self.db, payments, bot=bot)
        self.assertEqual(bot.sent, [])
        refreshed_a = await self.shop.order(order_a['id'])
        self.assertGreater(refreshed_a['reconcile_at'], in_seconds(1700))

        # 2nd failing batch -> still silent; 3rd failing batch -> alerts once.
        await self.db.execute("UPDATE orders SET reconcile_at=NULL WHERE id=?", (order_a['id'],))
        await self.db.execute("UPDATE orders SET reconcile_at=? WHERE id=?", (in_seconds(3600), order_b['id']))
        await reconcile_external(self.cfg, self.db, payments, bot=bot)
        self.assertEqual(bot.sent, [])

        await self.db.execute("UPDATE orders SET reconcile_at=NULL WHERE id=?", (order_a['id'],))
        await reconcile_external(self.cfg, self.db, payments, bot=bot)
        self.assertEqual(len(bot.sent), 1)
        self.assertIn('HTTP 503', bot.sent[0][1])

        # Mixed batch (one success, one failure) keeps the alert unresolved.
        payments.reconcile = AsyncMock(side_effect=[False, fail_exc])
        await self.db.execute("UPDATE orders SET reconcile_at=NULL WHERE id IN (?,?)", (order_a['id'], order_b['id']))
        await reconcile_external(self.cfg, self.db, payments, bot=bot)
        row_mid = await self.db.read("SELECT resolved_at FROM ops_alerts WHERE alert_key='reconcile:merchant001'")
        self.assertIsNone(row_mid['resolved_at'])

        # Fully healthy batch resolves alert even when reconcile_failure_at wasn't on the order row.
        await self.db.execute("UPDATE orders SET reconcile_failure_at=NULL, reconcile_at=NULL WHERE id=?", (order_a['id'],))
        await self.db.execute("UPDATE orders SET reconcile_at=? WHERE id=?", (in_seconds(3600), order_b['id']))
        payments.reconcile = AsyncMock(return_value=False)
        await reconcile_external(self.cfg, self.db, payments, bot=bot)
        row_done = await self.db.read("SELECT resolved_at FROM ops_alerts WHERE alert_key='reconcile:merchant001'")
        self.assertIsNotNone(row_done['resolved_at'])

        # An order with empty external_id must not falsely resolve an active provider alert.
        await self.db.execute(
            "UPDATE ops_alerts SET resolved_at=NULL WHERE alert_key='reconcile:merchant001'"
        )
        empty_ext = await self.shop.create_order(1001, 1, 'merchant001')
        await self.db.execute(
            "UPDATE orders SET external_id='', invoice_sending_at=?, reconcile_at=NULL WHERE id=?",
            (in_seconds(-180), empty_ext['id']),
        )
        await self.db.execute("UPDATE orders SET reconcile_at=? WHERE id IN (?,?)",
                              (in_seconds(3600), order_a['id'], order_b['id']))
        await reconcile_external(self.cfg, self.db, payments, bot=bot)
        row_still_open = await self.db.read("SELECT resolved_at FROM ops_alerts WHERE alert_key='reconcile:merchant001'")
        self.assertIsNone(row_still_open['resolved_at'])

    async def test_resolve_ops_alert_skips_write_when_nothing_unresolved(self):
        with patch.object(self.db, 'execute', new_callable=AsyncMock) as exec_mock:
            await resolve_ops_alert(self.db, 'reconcile:stars:0')
        exec_mock.assert_not_awaited()

    async def test_welcome_delivery_drops_corrupt_row_without_blocking_valid_job(self):
        await self.db.set_setting('greeting_enabled', '1')
        await self.db.set_setting('greeting_auto_new', '1')
        delivery = WelcomeDelivery()
        request = ChatJoinRequest(
            chat=Chat(id=-100987, type='channel', title='Open channel'),
            from_user=User(id=101, first_name='User', is_bot=False),
            user_chat_id=123456789012,
            date=datetime.now(timezone.utc),
        )
        bot = SimpleNamespace(
            me=AsyncMock(return_value=SimpleNamespace(username='test_bot')),
            send_message=AsyncMock(return_value=True),
            approve_chat_join_request=AsyncMock(return_value=True),
        )
        await self.db.execute(
            "INSERT INTO greeting_events(id,chat_id,user_id,requested_at) VALUES('ev-bad',-100987,999,1)"
        )
        await self.db.execute(
            "INSERT INTO welcome_requests(delivery_key,requested_at) VALUES('bad-key',1)"
        )
        await self.db.execute(
            "INSERT INTO welcome_deliveries(delivery_key,event_id,request_json,retry_at) VALUES('bad-key','ev-bad','{broken',1)"
        )
        await greet_request(bot, self.db, request, update_id=5001, delivery=delivery)

        handled = await delivery.process_batch(bot, self.db)
        self.assertEqual(handled, 2)
        self.assertIsNone(await self.db.read("SELECT 1 FROM welcome_deliveries WHERE delivery_key='bad-key'"))
        self.assertIsNone(await self.db.read('SELECT 1 FROM welcome_deliveries'))
        bot.send_message.assert_awaited_once()
