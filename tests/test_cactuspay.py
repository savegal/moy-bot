from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode
from uuid import uuid4

from aiohttp.test_utils import TestClient, TestServer
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNotFound
from aiogram.types import Update

from aurora_bot.access import AccessManager
from aurora_bot.admin_ui import PROVIDERS
from aurora_bot.analytics import owner_pnl_summary, partner_balance
from aurora_bot.config import Config
from aurora_bot.db import Database, in_seconds, now
from aurora_bot.handlers_admin import router as admin_router
from aurora_bot.handlers_user import router as user_router
from aurora_bot.payments import (
    BankWebhookUnauthorized,
    CactusPayAdapter,
    GatewayError,
    GatewayUnavailable,
    Payments,
)
from aurora_bot.server import make_app
from aurora_bot.service import Shop, ShopError
from aurora_bot.workers import reconcile_external


class _OfflineTelegram(AiohttpSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.sent_messages = []

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        match method.__api_method__:
            case 'sendRichMessage' | 'sendRichMessageDraft':
                raise TelegramNotFound(method=method, message='Method not found')
            case 'sendMessage':
                msg = SimpleNamespace(message_id=len(self.calls), text=method.text, delete=AsyncMock())
                self.sent_messages.append(msg)
                return msg
            case 'getMe':
                return SimpleNamespace(id=123, is_bot=True, first_name='Bot', username='aurora_test_bot')
            case 'getChat':
                return SimpleNamespace(type='channel', title='Channel', username=None, active_usernames=None)
            case 'getChatMember':
                if method.user_id != bot.id:
                    return SimpleNamespace(status='member')
                return SimpleNamespace(status='administrator', can_invite_users=True, can_restrict_members=True)
            case 'createChatInviteLink':
                return SimpleNamespace(invite_link=f'https://t.me/+test-{method.chat_id}')
            case 'createInvoiceLink':
                return f'https://t.me/$invoice-{method.payload}'
            case _:
                return True

    def for_method(self, name: str):
        return [call for call in self.calls if call.__api_method__ == name]


class CactusPayConfigTests(unittest.TestCase):
    def test_config_from_env_parses_and_validates_cactuspay(self):
        with patch.dict(os.environ, {
            'BOT_TOKEN': '123:mock',
            'ADMIN_IDS': '99',
            'ENABLE_EXTERNAL_PAYMENTS': '1',
            'PUBLIC_BASE_URL': 'https://aurorapay.shop/',
            'CACTUSPAY_TOKEN': '  secret_cactus_token  ',
            'CACTUSPAY_URL': 'https://lk.cactuspay.pro/api/',
        }, clear=True), patch('aurora_bot.config._load_dotenv'):
            config = Config.from_env()
        self.assertEqual(config.cactuspay_token, 'secret_cactus_token')
        self.assertEqual(config.cactuspay_url, 'https://lk.cactuspay.pro/api')
        self.assertTrue(config.cactuspay_configured)
        self.assertTrue(config.cactuspay_enabled)

        for bad_url in ('http://lk.cactuspay.pro/api', 'https://lk.cactuspay.pro/api?x=1', 'https://u:p@lk.cactuspay.pro'):
            with self.subTest(bad_url=bad_url), patch.dict(os.environ, {
                'BOT_TOKEN': '123:mock',
                'ADMIN_IDS': '99',
                'CACTUSPAY_URL': bad_url,
            }, clear=True), patch('aurora_bot.config._load_dotenv'):
                with self.assertRaises(ValueError):
                    Config.from_env()


class CactusPayAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(str(Path(self.tmp.name) / 'shop.sqlite3'))
        await self.db.init()
        await self.db.set_setting('support_url', 'https://t.me/shop_support')
        await self.db.set_setting('partner_sbp_fee_pct', '25')
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111,-100222', duration_days=30, rub=900, stars=450 WHERE id=1")
        self.shop = Shop(self.db)
        self.access = AccessManager(self.db, self.shop)
        self.config = Config(
            '123:mock',
            frozenset({99}),
            db_path=self.db.path,
            allow_external_methods=True,
            public_base_url='https://aurorapay.shop',
            cactuspay_token='cactus-secret-token',
        )
        self.payments = Payments(self.config, self.shop)
        self.session = _OfflineTelegram()
        self.bot = Bot(self.config.token, session=self.session)
        self.addAsyncCleanup(self.bot.session.close)
        await self.db.register(202, 'buyer', 'Buyer')

    def start_dispatcher(self):
        self.dp = Dispatcher(db=self.db, shop=self.shop, payments=self.payments,
                             config=self.config, access=self.access)
        self.dp.include_router(admin_router)
        self.dp.include_router(user_router)
        self.addAsyncCleanup(self.close_dispatcher)

    async def close_dispatcher(self):
        for router in (admin_router, user_router):
            if router in self.dp.sub_routers:
                self.dp.sub_routers.remove(router)
            router._parent_router = None
        await self.dp.fsm.close()

    def last_inline_keyboard(self):
        return next(
            msg.reply_markup.inline_keyboard
            for msg in reversed(self.session.for_method('sendMessage'))
            if getattr(msg.reply_markup, 'inline_keyboard', None) is not None
        )

    async def click(self, uid: int, data: str):
        msg = {'message_id': 1, 'date': 1794220000,
               'from': {'id': uid, 'first_name': 'Buyer', 'is_bot': False},
               'chat': {'id': uid, 'type': 'private'}, 'text': 'menu'}
        upd = {'update_id': 1, 'callback_query': {
            'id': 'cb-1', 'from': {'id': uid, 'first_name': 'Buyer', 'is_bot': False},
            'chat_instance': 'test', 'message': msg, 'data': data,
        }}
        await self.dp.feed_update(self.bot, Update.model_validate(upd))

    async def test_payments_autowires_cactuspay_and_respects_checkout_toggle(self):
        self.assertIsInstance(self.payments.bank_adapter, CactusPayAdapter)
        self.assertEqual(self.payments.bank_provider, 'cactuspay')
        self.assertEqual(self.payments.bank_checkout_provider, 'cactuspay')
        self.assertIn('cactuspay', PROVIDERS)

        disabled_cfg = Config('123:mock', frozenset({99}), allow_external_methods=False,
                              public_base_url='', cactuspay_token='cactus-secret-token')
        disabled_payments = Payments(disabled_cfg, Shop(self.db))
        self.assertEqual(disabled_payments.bank_provider, 'cactuspay')
        self.assertIsNone(disabled_payments.bank_checkout_provider)

        empty_cfg = Config('123:mock', frozenset({99}), allow_external_methods=True,
                           public_base_url='https://aurorapay.shop')
        self.assertIsNone(Payments(empty_cfg, Shop(self.db)).bank_adapter)

    async def test_cactus_credit_uses_reported_fee_and_usd_per_order(self):
        await self.db.set_setting('partner_sbp_fee_pct', '14')
        await self.db.register(301)
        await self.db.execute(
            "INSERT INTO partners(user_id,project_name,share_pct,status,created_at) VALUES(301,'Test',80,'active',?)",
            (now(),),
        )
        entries = []
        for offset, (gross, fee, usd) in enumerate(((747, 171, '5.7501'), (1007, 161, '8.4561'),
                                                   (1007, 161, '8.4561'), (806, 185, '6.2043'))):
            uid = 400 + offset
            await self.db.register(uid)
            await self.db.execute('UPDATE tariffs SET rub=? WHERE id=1', (gross,))
            order = await self.shop.create_order(uid, 1, 'cactuspay')
            if not offset:
                await self.db.execute('UPDATE orders SET partner_id=301 WHERE id=?', (order['id'],))
            reference = str(uuid4())
            await self.shop.set_external(order['id'], 'cactuspay', reference, 'https://pay.example/invoice')
            await self.shop.settle(order['id'], 'cactuspay', external_id=reference)
            notice = (f'✅ Успешная оплата!  ©️ Test\n💱 Сумма: {gross} руб.\n➗ Комиссия: {fee} руб.\n'
                      f'💲 Зачислено: {usd} USD\n〰️ {reference}')
            entries.append((order['id'], notice, gross - fee, usd))

        before = await owner_pnl_summary(self.db, None)
        self.assertEqual(before['cash_net_rub'], 3067.62)
        self.assertEqual((before['own_cactus_pending'], before['partner_cactus_pending']), (3, 1))
        first_id, first_notice, _, _ = entries[0]
        with self.assertRaisesRegex(ShopError, 'Идентификатор'):
            await self.shop.record_cactus_credit(entries[1][0], first_notice, 99)
        with self.assertRaisesRegex(ShopError, 'Сумма'):
            await self.shop.record_cactus_credit(first_id, first_notice.replace('747 руб.', '746 руб.'), 99)

        self.start_dispatcher()
        await self.click(99, f'adm:cactuscredit:{first_id}')
        await self.dp.feed_update(self.bot, Update.model_validate({'update_id': 2, 'message': {
            'message_id': 2, 'date': 1794220000, 'from': {'id': 99, 'is_bot': False, 'first_name': 'Admin'},
            'chat': {'id': 99, 'type': 'private'}, 'text': first_notice,
        }}))
        self.assertIn('5.7501 USD', self.session.sent_messages[-1].text)
        self.assertFalse(await self.shop.record_cactus_credit(first_id, first_notice, 99))
        with self.assertRaisesRegex(ShopError, 'другие данные'):
            await self.shop.record_cactus_credit(first_id, first_notice.replace('171 руб.', '172 руб.'), 99)
        for order_id, notice, _, _ in entries[1:]:
            self.assertTrue(await self.shop.record_cactus_credit(order_id, notice, 99))
        for order_id, _, net, usd in entries:
            saved = await self.shop.order(order_id)
            self.assertEqual((saved['net_rub'], saved['cactus_credit_usd']), (net, usd))

        after = await owner_pnl_summary(self.db, None)
        self.assertEqual(after['cash_net_rub'], 2889)
        self.assertEqual((after['own_cactus_pending'], after['partner_cactus_pending']), (0, 0))
        self.assertEqual((await partner_balance(self.db, 301))['available_rub'], 460.8)

    async def test_create_and_lookup_invoice_validation(self):
        adapter = self.payments.bank_adapter
        order = await self.shop.create_order(202, 1, 'cactuspay')

        with patch('aurora_bot.payments._json_post', new_callable=AsyncMock) as post:
            post.return_value = {
                'status': 'success',
                'response': {
                    'id': '26cf9fd3-15ce-47b2-b515-aa5fef73ccaa',
                    'url': 'https://pay.cactuspay.pro/26cf9fd3-15ce-47b2-b515-aa5fef73ccaa',
                    'request_check': False,
                },
            }
            invoice = await adapter.create_invoice(order)

        self.assertEqual(invoice.external_id, '26cf9fd3-15ce-47b2-b515-aa5fef73ccaa')
        self.assertEqual(invoice.amount_minor, 90000)
        self.assertEqual(invoice.status, 'pending')
        self.assertEqual(invoice.payment_url, 'https://pay.cactuspay.pro/26cf9fd3-15ce-47b2-b515-aa5fef73ccaa')
        call_url, call_payload = post.await_args.args
        self.assertEqual(call_url, 'https://lk.cactuspay.pro/api/?method=create')
        self.assertEqual(call_payload['token'], 'cactus-secret-token')
        self.assertEqual(call_payload['order_id'], order['id'])
        self.assertEqual(call_payload['amount'], 900)
        self.assertEqual(call_payload['currency'], 'RUB')

        # Minimum RUB check rejects < 100 RUB without calling network.
        with patch('aurora_bot.payments._json_post', new_callable=AsyncMock) as post_min:
            with self.assertRaises(GatewayError):
                await adapter.create_invoice({**order, 'amount_rub': 99})
            post_min.assert_not_awaited()

        # Provider error & unsafe URL checks.
        with patch('aurora_bot.payments._json_post', new_callable=AsyncMock) as post_err:
            post_err.return_value = {'status': 'error', 'response': 'Сумма должна быть не менее 100'}
            with self.assertRaises(GatewayError):
                await adapter.create_invoice(order)
            post_err.return_value = {'status': 'success', 'response': {'id': 'abc', 'url': 'http://insecure.example'}}
            with self.assertRaises(GatewayError):
                await adapter.create_invoice(order)

        # Lookup statuses: not found, WAIT, ACCEPT, EXPIRED, error, bad order_id.
        with patch('aurora_bot.payments._json_post', new_callable=AsyncMock) as post_get:
            post_get.return_value = {'status': 'error', 'response': 'Такого платежа не существует'}
            self.assertIsNone(await adapter.lookup_invoice(order))

            post_get.return_value = {
                'status': 'success',
                'response': {
                    'id': '26cf9fd3-15ce-47b2-b515-aa5fef73ccaa',
                    'order_id': order['id'],
                    'amount': '900',
                    'total_amount': '900',
                    'status': 'WAIT',
                },
            }
            wait_inv = await adapter.lookup_invoice(order)
            self.assertEqual(wait_inv.status, 'pending')

            post_get.return_value['response']['status'] = 'ACCEPT'
            post_get.return_value['response']['amount'] = '900.00'
            paid_inv = await adapter.lookup_invoice(order)
            self.assertEqual(paid_inv.status, 'paid')
            self.assertEqual(paid_inv.amount_minor, 90000)

            # Numeric `id` (int or numeric string) from `method=get` preserves stored UUID when order_id matches.
            uuid_ext = '26cf9fd3-15ce-47b2-b515-aa5fef73ccaa'
            uuid_order = {**order, 'external_id': uuid_ext}
            for numeric_id in (123456, '123456'):
                post_get.return_value = {
                    'status': 'success',
                    'response': {'id': numeric_id, 'order_id': order['id'], 'amount': '900', 'status': 'ACCEPT'},
                }
                compat_inv = await adapter.lookup_invoice(uuid_order, webhook_invoice_id=uuid_ext)
                self.assertEqual(compat_inv.external_id, uuid_ext)
                mismatched_inv = await adapter.lookup_invoice(uuid_order, webhook_invoice_id='other-uuid')
                self.assertEqual(mismatched_inv.external_id, '123456')

            post_get.return_value['response']['status'] = 'CANCEL'
            self.assertEqual((await adapter.lookup_invoice(order)).status, 'expired')

            post_get.return_value = {'status': 'error', 'response': 'Временная ошибка БД'}
            with self.assertRaises(GatewayUnavailable):
                await adapter.lookup_invoice(order)

            post_get.return_value = {
                'status': 'success',
                'response': {'id': 'abc', 'order_id': 'wrong-order', 'amount': '900', 'status': 'ACCEPT'},
            }
            with self.assertRaises(GatewayError):
                await adapter.lookup_invoice(order)

    async def test_webhook_callback_to_verify_settles_pending_and_expired_idempotently(self):
        order = await self.shop.create_order(202, 1, 'cactuspay')
        ext_id = '26cf9fd3-15ce-47b2-b515-aa5fef73ccaa'
        await self.shop.set_external(order['id'], 'cactuspay', ext_id, f'https://pay.cactuspay.pro/{ext_id}')
        await self.db.execute('UPDATE orders SET expires_at=?, status=? WHERE id=?',
                              (in_seconds(-10), 'expired', order['id']))

        webhook_form = urlencode({
            'id': ext_id,
            'order_id': order['id'],
            'amount': '900',
            'total_amount': '900',
            'status': 'ACCEPT',
            'type': 'ONE-TIME',
        })
        wait_form = urlencode({
            'id': ext_id,
            'order_id': order['id'],
            'amount': '900',
            'status': 'WAIT',
        })

        async with TestClient(TestServer(make_app(self.config, self.shop, self.payments))) as client:
            route = '/webhooks/payments/cactuspay'

            # Malformed payloads rejected with 400 without touching CactusPay API.
            with patch('aurora_bot.payments._json_post', new_callable=AsyncMock) as post:
                for bad_body in (
                    '',
                    'garbage',
                    urlencode({'order_id': order['id'], 'status': 'ACCEPT'}),
                    urlencode({'id': ext_id, 'order_id': order['id'], 'status': '', 'amount': '900'}),
                    urlencode({'id': ext_id, 'order_id': order['id'], 'amount': 'bad'}),
                    urlencode({'id': ext_id, 'order_id': order['id'], 'status': 'ACCEPT', 'amount': 'bad'}),
                ):
                    resp = await client.post(route, data=bad_body,
                                             headers={'Content-Type': 'application/x-www-form-urlencoded'})
                    self.assertEqual(resp.status, 400)
                # Non-ACCEPT webhook ignored cleanly even with zero amount.
                for non_accept in (
                    wait_form,
                    urlencode({'id': ext_id, 'order_id': order['id'], 'amount': '0', 'status': 'WAIT'}),
                ):
                    wait_resp = await client.post(route, data=non_accept,
                                                  headers={'Content-Type': 'application/x-www-form-urlencoded'})
                    self.assertEqual(wait_resp.status, 200)
                # Mismatched invoice ID rejected.
                wrong_id = await client.post(
                    route,
                    data=urlencode({'id': 'other-id', 'order_id': order['id'], 'amount': '900', 'status': 'ACCEPT'}),
                    headers={'Content-Type': 'application/x-www-form-urlencoded'},
                )
                self.assertEqual(wrong_id.status, 400)
                post.assert_not_awaited()

            # Spoofed ACCEPT when CactusPay API says WAIT or wrong amount must NOT settle (returns 503).
            with patch('aurora_bot.payments._json_post', new_callable=AsyncMock) as post:
                for fake_resp in (
                    {'status': 'error', 'response': 'Такого платежа не существует'},
                    {'status': 'success', 'response': {'id': ext_id, 'order_id': order['id'], 'amount': '900', 'status': 'WAIT'}},
                    {'status': 'success', 'response': {'id': ext_id, 'order_id': order['id'], 'amount': '100', 'status': 'ACCEPT'}},
                ):
                    post.return_value = fake_resp
                    resp = await client.post(route, data=webhook_form,
                                             headers={'Content-Type': 'application/x-www-form-urlencoded'})
                    self.assertEqual(resp.status, 503)
                    self.assertEqual((await self.shop.order(order['id']))['status'], 'expired')
                    self.assertEqual(await self.shop.purchases(202), [])

            # Minimal webhook without `status` (id + order_id + amount) triggers Callback-to-Verify and settles.
            minimal_form = urlencode({'id': ext_id, 'order_id': order['id'], 'amount': '900'})
            with patch('aurora_bot.payments._json_post', new_callable=AsyncMock) as post:
                post.return_value = {
                    'status': 'success',
                    'response': {
                        'id': ext_id,
                        'order_id': order['id'],
                        'amount': '900',
                        'total_amount': '900',
                        'status': 'ACCEPT',
                    },
                }
                for payload_body in (minimal_form, webhook_form, webhook_form):
                    resp = await client.post(route, data=payload_body,
                                             headers={'Content-Type': 'application/x-www-form-urlencoded'})
                    self.assertEqual(resp.status, 200)

        settled = await self.shop.order(order['id'])
        self.assertEqual(settled['status'], 'paid')
        self.assertEqual(settled['fee_pct'], 25.0)
        self.assertEqual(settled['net_rub'], 675.0)
        purchases = await self.shop.purchases(202)
        self.assertEqual(len(purchases), 1)
        self.assertEqual(len(await self.shop.purchase_grants(purchases[0]['id'])), 2)

    async def test_unconfigured_webhook_returns_401_directly(self):
        adapter = CactusPayAdapter(Config('123:mock', frozenset({99})))
        with self.assertRaises(BankWebhookUnauthorized):
            adapter.authenticate_webhook(b'order_id=1&id=2&status=ACCEPT&amount=100', {})

    async def test_checkout_timeout_retry_and_worker_recovery(self):
        self.start_dispatcher()
        await self.click(202, 'pay_options:1')
        buttons = self.last_inline_keyboard()
        self.assertEqual(buttons[0][0].callback_data, 'ext_pay:cactuspay:1')
        self.assertIn('Карта РФ / СБП', buttons[0][0].text)

        # First create times out -> sends loading post, deletes it, alerts admin once, reports error, keeps order retryable.
        before_fail = len(self.session.for_method('sendMessage'))
        with patch('aurora_bot.payments._json_post', new_callable=AsyncMock, side_effect=TimeoutError):
            await self.click(202, 'ext_pay:cactuspay:1')
        fail_msgs = self.session.for_method('sendMessage')[before_fail:]
        self.assertIn('Подождите', fail_msgs[0].text)
        self.assertIn('Не удалось создать счёт', fail_msgs[-1].text)
        self.assertEqual(fail_msgs[-1].reply_markup.inline_keyboard[0][0].callback_data, 'pay_options:1')
        self.session.sent_messages[before_fail].delete.assert_awaited_once()
        self.assertTrue(any(m.chat_id == 99 and 'cactuspay' in m.text for m in fail_msgs))
        pending = await self.db.read("SELECT * FROM orders WHERE user_id=202 AND provider='cactuspay'")
        self.assertTrue(pending['invoice_sending_at'])
        self.assertEqual(pending['external_id'], '')

        ext_id = 'inv-retry-1'
        before_retry = len(self.session.for_method('sendMessage'))
        with patch('aurora_bot.payments._json_post', new_callable=AsyncMock) as post:
            post.return_value = {
                'status': 'success',
                'response': {'id': ext_id, 'url': f'https://pay.cactuspay.pro/{ext_id}', 'request_check': False},
            }
            await self.click(202, 'ext_pay:cactuspay:1')
        self.assertEqual(post.await_args.args[1]['order_id'], pending['id'])
        retry_msgs = self.session.for_method('sendMessage')[before_retry:]
        self.assertIn('Подождите', retry_msgs[0].text)
        self.session.sent_messages[-2].delete.assert_awaited_once()
        markup = self.last_inline_keyboard()
        self.assertEqual(markup[0][0].url, f'https://pay.cactuspay.pro/{ext_id}')

        # Reopening already-issued invoice skips the loading post and does not hit API.
        before_reuse = len(self.session.for_method('sendMessage'))
        with patch('aurora_bot.payments._json_post', new_callable=AsyncMock) as post_reuse:
            await self.click(202, 'ext_pay:cactuspay:1')
            post_reuse.assert_not_awaited()
        reuse_msgs = self.session.for_method('sendMessage')[before_reuse:]
        self.assertFalse(any('Подождите' in msg.text for msg in reuse_msgs))

        # Manual check while WAIT shows primary pay button again.
        with patch('aurora_bot.payments._json_post', new_callable=AsyncMock) as post_wait:
            post_wait.return_value = {
                'status': 'success',
                'response': {'id': ext_id, 'order_id': pending['id'], 'amount': '900', 'status': 'WAIT'},
            }
            await self.click(202, f"check:{pending['id']}")
        recheck_buttons = self.last_inline_keyboard()
        self.assertEqual(recheck_buttons[1][0].style, 'primary')
        self.assertEqual(recheck_buttons[1][0].url, f'https://pay.cactuspay.pro/{ext_id}')

        # Background worker settles without webhook when CactusPay returns ACCEPT.
        with patch('aurora_bot.payments._json_post', new_callable=AsyncMock) as post_accept:
            post_accept.return_value = {
                'status': 'success',
                'response': {'id': ext_id, 'order_id': pending['id'], 'amount': '900', 'status': 'ACCEPT'},
            }
            await reconcile_external(self.config, self.db, self.payments)
        self.assertEqual((await self.shop.order(pending['id']))['status'], 'paid')

    async def test_promo_below_100_hides_cactuspay_button_and_blocks_stale_click(self):
        self.start_dispatcher()
        await self.db.execute(
            "INSERT INTO promos(code, discount, discount_percent, max_uses, enabled) VALUES('BIGOFF', 850, 0, 10, 1)"
        )
        await self.db.execute("UPDATE users SET active_promo='BIGOFF' WHERE user_id=202")
        await self.click(202, 'pay_options:1')
        buttons = [btn for row in self.last_inline_keyboard() for btn in row]
        self.assertFalse(any(btn.callback_data and btn.callback_data.startswith('ext_pay:cactuspay:') for btn in buttons))

        # Stale button clicked after promo activation shows alert without creating a dead order.
        await self.click(202, 'ext_pay:cactuspay:1')
        self.assertTrue(self.session.for_method('answerCallbackQuery')[-1].show_alert)
        self.assertIn('100', self.session.for_method('answerCallbackQuery')[-1].text)
        self.assertIsNone(await self.db.read("SELECT * FROM orders WHERE user_id=202 AND provider='cactuspay'"))

    async def test_admin_payments_screen_shows_cactuspay_status_and_webhook_route(self):
        self.start_dispatcher()
        await self.click(99, 'adm:payments')
        panel_text = self.session.for_method('sendMessage')[-1].text
        self.assertIn('cactuspay', panel_text)
        self.assertIn('/webhooks/payments/cactuspay', panel_text)
        self.assertIn('оплата включена', panel_text)

    def _setup_dual_external_providers(self):
        self.config = Config(
            '123:mock', frozenset({99}), db_path=self.db.path,
            allow_external_methods=True, public_base_url='https://aurorapay.shop',
            cactuspay_token='cactus-secret-token', cryptopay_token='crypto-test-token',
        )
        self.shop = Shop(self.db)
        self.access = AccessManager(self.db, self.shop)
        self.payments = Payments(self.config, self.shop)
        self.start_dispatcher()

    async def test_switching_from_cryptopay_to_cactuspay_and_stars_on_same_tariff(self):
        self._setup_dual_external_providers()

        with patch.object(
            self.payments.crypto, 'create', new=AsyncMock(return_value=('cp-sw-1', 'https://t.me/CryptoBot?start=sw1'))
        ):
            await self.click(202, 'ext_pay:cryptopay:1')
        self.assertEqual(self.last_inline_keyboard()[0][0].url, 'https://t.me/CryptoBot?start=sw1')

        with patch('aurora_bot.payments._json_post', new_callable=AsyncMock) as post:
            post.return_value = {
                'status': 'success',
                'response': {'id': 'cac-sw-1', 'url': 'https://pay.cactuspay.pro/cac-sw-1', 'request_check': False},
            }
            await self.click(202, 'ext_pay:cactuspay:1')
            post.assert_awaited_once()
        self.assertEqual(self.last_inline_keyboard()[0][0].url, 'https://pay.cactuspay.pro/cac-sw-1')

        stars_order = await self.shop.create_order(202, 1, 'stars')
        self.assertTrue(await self.shop.authorize_stars(stars_order['id'], 202, stars_order['amount_stars'], 'chk-sw'))

    async def test_switching_external_providers_transfers_shared_promo_exclusively(self):
        await self.db.register(303, 'bob', 'Bob')
        await self.db.execute("INSERT INTO promos(code, discount, max_uses, enabled, is_personal) VALUES('SWITCH1', 100, 1, 1, 0)")
        await self.shop.activate_promo(202, 'SWITCH1')
        await self.shop.activate_promo(303, 'SWITCH1')
        self._setup_dual_external_providers()

        with patch.object(
            self.payments.crypto, 'create', new=AsyncMock(return_value=('cp-pr-1', 'https://t.me/CryptoBot?start=pr1'))
        ):
            await self.click(202, 'ext_pay:cryptopay:1')
        cp_order = await self.db.read("SELECT * FROM orders WHERE user_id=202 AND provider='cryptopay'")
        self.assertEqual(cp_order['promo_code'], 'SWITCH1')

        with patch('aurora_bot.payments._json_post', new_callable=AsyncMock) as post_303:
            await self.click(303, 'ext_pay:cactuspay:1')
            post_303.assert_not_awaited()

        with patch('aurora_bot.payments._json_post', new_callable=AsyncMock) as post_202:
            post_202.return_value = {
                'status': 'success',
                'response': {'id': 'cac-pr-1', 'url': 'https://pay.cactuspay.pro/cac-pr-1', 'request_check': False},
            }
            await self.click(202, 'ext_pay:cactuspay:1')
            post_202.assert_awaited_once()
        self.assertEqual(self.last_inline_keyboard()[0][0].url, 'https://pay.cactuspay.pro/cac-pr-1')
        self.assertEqual((await self.shop.order(cp_order['id']))['status'], 'expired')

        with patch.object(self.payments.crypto, 'create', new=AsyncMock()) as cp_303:
            await self.click(303, 'ext_pay:cryptopay:1')
            cp_303.assert_not_awaited()

    async def test_cactuspay_timeout_allows_switching_to_cryptopay(self):
        self._setup_dual_external_providers()

        with patch('aurora_bot.payments._json_post', new_callable=AsyncMock, side_effect=TimeoutError):
            await self.click(202, 'ext_pay:cactuspay:1')

        with patch.object(
            self.payments.crypto, 'create', new=AsyncMock(return_value=('cp-after-to', 'https://t.me/CryptoBot?start=to1'))
        ):
            await self.click(202, 'ext_pay:cryptopay:1')
        self.assertEqual(self.last_inline_keyboard()[0][0].url, 'https://t.me/CryptoBot?start=to1')
