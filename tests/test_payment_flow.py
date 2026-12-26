from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest, TelegramNotFound
from aiogram.types import BufferedInputFile, CopyTextButton, InlineKeyboardButton, ReplyKeyboardMarkup, StarTransactions, Update

from aurora_bot.access import AccessManager
from aurora_bot.alerts import dispatch_cold_start_nudges
from aurora_bot.analytics import (
    acquisition_summary, campaign_delivered, campaign_summary, funnel_summary, owner_pnl_summary, partner_balance,
    partners_report, payment_breakdown, prepare_campaign, product_sales, record_engagement, record_invoice_failure,
    storefront_conversion_summary,
)
from aurora_bot.config import Config
from aurora_bot.db import Database, in_seconds, now
from aurora_bot.handlers_admin import router as admin_router
from aurora_bot.handlers_user import project_menu_settings, router as user_router
from aurora_bot.owner_reports import experiment_results, owner_sales_funnel, traffic_revenue
from aurora_bot.payments import BankInvoice, BankWebhook, BankWebhookUnauthorized, GatewayUnavailable, Payments
from aurora_bot.pushes import push_settings, send_promo_push_to_user, send_review_push_to_user
from aurora_bot.server import make_app
from aurora_bot.service import Shop
from aurora_bot.storefront import INLINE_LAYOUT, LAYOUT_SETTING, POST_LAYOUT
from aurora_bot.ui import MENU_CATALOG, MENU_HELP, MENU_HELP_SIMPLE, MENU_HOME, MENU_INFO, MENU_PROFILE, cb, embed_post_buttons, kb, link
from aurora_bot.workers import maintain_access, reconcile_external, reconcile_stars


class OfflineTelegram(AiohttpSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.ledger = StarTransactions(transactions=[])
        self.rich_supported = False
        self.rich_drafts_supported = False

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        match method.__api_method__:
            case 'sendRichMessage':
                if not self.rich_supported:
                    raise TelegramNotFound(method=method, message='Method not found')
                return True
            case 'sendRichMessageDraft':
                if not self.rich_drafts_supported:
                    raise TelegramNotFound(method=method, message='Method not found')
                return True
            case 'getMe':
                return SimpleNamespace(username='test_store_bot')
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
            case 'getStarTransactions':
                return self.ledger
            case _:
                return True

    def for_method(self, method):
        return [call for call in self.calls if call.__api_method__ == method]


class PaymentFlowTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Database(str(Path(self.directory.name) / 'shop.db'))
        await self.db.init()
        await self.db.set_setting('support_url', 'https://t.me/shop_support')
        await self.db.set_setting('join_welcome', media_id='test-image', media_type='photo')
        await self.db.execute("UPDATE tariffs SET channel_ids='-1001,-1002,-1003,-1004', duration_days=30 WHERE id=1")
        self.shop = Shop(self.db)
        self.access = AccessManager(self.db, self.shop)
        self.config = Config('123:mock', frozenset({99}), allow_external_methods=True,
                             project_2328='project', key_2328='secret', public_base_url='https://shop.example')
        self.payments = Payments(self.config, self.shop)
        self.session = OfflineTelegram()
        self.bot = Bot(self.config.token, session=self.session)
        self.addAsyncCleanup(self.bot.session.close)
        self.request_time = int(time())

    def user(self, uid):
        return {'id': uid, 'first_name': 'Tester', 'is_bot': False}

    def message(self, uid, **fields):
        return {'message_id': 1, 'date': 1794220000, 'from': self.user(uid),
                'chat': {'id': uid, 'type': 'private'}, **fields}

    async def feed(self, **data):
        await self.dp.feed_update(self.bot, Update.model_validate({'update_id': 1, **data}))

    async def click(self, uid, callback_data, *, native=False):
        if native:
            message = self.message(uid, rich_message={'blocks': [
                {'type': 'buttons', 'buttons': [{'text': 'Открыть', 'callback_data': callback_data}]},
            ]})
            message['from'] = {**self.user(123), 'is_bot': True}
        else:
            message = self.message(uid, text='menu')
        await self.feed(callback_query={'id': 'callback', 'from': self.user(uid), 'chat_instance': 'test',
                                        'message': message, 'data': callback_data})

    async def join(self, uid, chat_id, invite=None, *, creator_id=123, invite_label=None):
        data = {'chat': {'id': chat_id, 'type': 'channel', 'title': 'Test'}, 'from': self.user(uid),
                'user_chat_id': uid, 'date': self.request_time}
        if invite:
            data['invite_link'] = {'invite_link': invite, 'creator': {**self.user(creator_id), 'is_bot': creator_id == 123},
                                   'creates_join_request': True, 'is_primary': False, 'is_revoked': False}
            if invite_label is not None:
                data['invite_link']['name'] = invite_label
        await self.feed(chat_join_request=data)

    async def test_first_visit_from_channel_greeting_opens_catalog_and_keeps_attribution(self):
        self.start_dispatcher()
        await self.db.set_setting('greeting_enabled', '1')
        await self.db.set_setting('greeting_auto_new', '1')
        await self.db.set_setting('reviews_visible', '1')
        await self.db.execute('INSERT INTO reviews(media_id,created_at) VALUES(?,?)', ('member-review', now()))
        await self.join(202, -100900)
        link = self.session.for_method('sendPhoto')[-1].reply_markup.inline_keyboard[0][0].url
        start = link.split('start=')[1]
        self.assertIsNone(await self.db.read('SELECT 1 FROM users WHERE user_id=202'))
        before = len(self.session.for_method('sendMessage'))
        await self.feed(message=self.message(202, text=f'/start {start}'))
        messages = self.session.for_method('sendMessage')[before:]
        self.assertEqual(len(messages), 1)
        callbacks = [button.callback_data for row in messages[0].reply_markup.inline_keyboard for button in row]
        self.assertIn('tariff:1', callbacks)
        reviews_button = messages[0].reply_markup.inline_keyboard[-1][0]
        self.assertEqual(reviews_button.text, '⭐ Отзывы участников')
        self.assertEqual(reviews_button.callback_data, 'contact:reviews:catalog')
        await self.click(202, reviews_button.callback_data)
        review = self.session.for_method('sendPhoto')[-1]
        self.assertEqual(review.photo, 'member-review')
        self.assertEqual(review.reply_markup.inline_keyboard[-1][0].callback_data, 'catalog')
        event = await self.db.read('SELECT bot_started_at FROM greeting_events WHERE id=?', (start[2:],))
        self.assertIsNotNone(event['bot_started_at'])
        await self.db.set_setting('reviews_visible', '0')
        await self.click(202, 'catalog')
        cat_btns = [b.callback_data for row in self.session.for_method('sendMessage')[-1].reply_markup.inline_keyboard
                    for b in row]
        self.assertIn('help_menu', cat_btns)
        self.assertIn('info', cat_btns)
        callbacks = cat_btns
        self.assertNotIn(reviews_button.callback_data, callbacks)

    async def test_premium_cold_nudge_opens_card_before_checkout(self):
        self.start_dispatcher()
        await self.db.register(202, 'test', 'Tester', via_start=True, is_premium=True)
        await self.db.execute('UPDATE users SET first_start_at=? WHERE user_id=202', (in_seconds(-1500),))
        await self.db.execute("UPDATE tariffs SET channel_ids='-1001',rub=900 WHERE id=5")
        self.assertEqual(await dispatch_cold_start_nudges(self.bot, self.db, self.shop), 1)
        offer = self.session.for_method('sendMessage')[-1].reply_markup.inline_keyboard[0][0]
        await self.click(202, offer.callback_data)
        self.assertFalse(self.session.for_method('createInvoiceLink'))
        self.assertIsNone(await self.db.read('SELECT 1 FROM orders WHERE user_id=202'))
        card = self.session.for_method('sendMessage')[-1].reply_markup.inline_keyboard
        self.assertIn('pay_options:5', [button.callback_data for row in card for button in row])

    async def membership(self, chat_id, *, administrator):
        bot = {**self.user(123), 'is_bot': True}
        left = {'status': 'left', 'user': bot}
        admin = {'status': 'administrator', 'user': bot, 'can_invite_users': True,
                 **dict.fromkeys(('can_be_edited', 'is_anonymous', 'can_manage_chat', 'can_delete_messages',
                                  'can_manage_video_chats', 'can_restrict_members', 'can_promote_members',
                                  'can_change_info', 'can_post_stories', 'can_edit_stories',
                                  'can_delete_stories', 'can_send_welcome_messages'), False)}
        await self.feed(my_chat_member={'chat': {'id': chat_id, 'type': 'channel', 'title': 'New channel'},
                                        'from': self.user(99), 'date': self.request_time,
                                        'old_chat_member': left if administrator else admin,
                                        'new_chat_member': admin if administrator else left})

    def start_dispatcher(self):
        self.dp = Dispatcher(db=self.db, shop=self.shop, access=self.access, config=self.config,
                             payments=self.payments)
        self.dp.include_router(admin_router)
        self.dp.include_router(user_router)
        self.addAsyncCleanup(self.close_dispatcher)

    async def close_dispatcher(self):
        for router in (admin_router, user_router):
            self.dp.sub_routers.remove(router)
            router._parent_router = None
        await self.dp.fsm.close()

    async def forward_channel_photo(self, chat_id):
        origin = {'type': 'channel', 'date': self.request_time, 'message_id': 10,
                  'chat': {'id': chat_id, 'type': 'channel', 'title': 'Forwarded channel'}}
        photo = [{'file_id': 'file', 'file_unique_id': 'unique', 'height': 100, 'width': 100}]
        await self.feed(message=self.message(99, forward_origin=origin, photo=photo))

    async def test_bank_adapter_checkout_reuses_invoice_and_validates_webhook_against_api(self):
        async def create(order):
            return BankInvoice(order['id'], 'bank-id', order['amount_rub'] * 100, 'RUB', 'pending',
                               'https://pay.example/checkout', in_seconds(900))

        adapter = SimpleNamespace(provider='test_bank', checkout_enabled=True, retries_creation=True,
                                  create_invoice=AsyncMock(side_effect=create), lookup_invoice=AsyncMock())
        self.payments = Payments(self.config, self.shop, bank_adapter=adapter)
        self.start_dispatcher()
        await self.click(202, 'pay_options:1')
        buttons = self.session.for_method('sendMessage')[-1].reply_markup.inline_keyboard
        self.assertEqual(buttons[0][0].callback_data, 'ext_pay:test_bank:1')
        self.assertIn('Карта РФ / СБП', buttons[0][0].text)
        self.assertTrue(buttons[1][0].url)
        for _ in range(2):
            await self.click(202, 'ext_pay:test_bank:1')
            markup = self.session.for_method('sendMessage')[-1].reply_markup.inline_keyboard
            self.assertEqual(markup[0][0].url, 'https://pay.example/checkout')
        adapter.create_invoice.assert_awaited_once()
        order = await self.db.read("SELECT * FROM orders WHERE provider='test_bank'")
        paid = replace(await create(order), status='paid')

        def authenticate(body, headers):
            if headers.get('X-Test-Auth') != 'verified':
                raise BankWebhookUnauthorized()
            return BankWebhook(order['id'], 'bank-id', 'paid')

        adapter.authenticate_webhook = authenticate
        async with TestClient(TestServer(make_app(self.config, self.shop, self.payments))) as client:
            route = '/webhooks/payments/test_bank'
            self.assertEqual((await client.post(route)).status, 401)
            adapter.lookup_invoice.assert_not_awaited()
            headers = {'X-Test-Auth': 'verified'}
            for mismatch in (replace(paid, amount_minor=paid.amount_minor - 1), replace(paid, external_id='other')):
                adapter.lookup_invoice.return_value = mismatch
                self.assertEqual((await client.post(route, headers=headers)).status, 503)
                self.assertEqual((await self.shop.order(order['id']))['status'], 'pending')
            adapter.lookup_invoice.return_value = paid
            for _ in range(2):
                self.assertEqual((await client.post(route, headers=headers)).status, 200)
        self.assertEqual(len(await self.shop.purchases(202)), 1)
        self.assertEqual((await self.shop.order(order['id']))['status'], 'paid')

    async def test_bank_adapter_worker_recovers_unbound_payment_and_revokes_refund(self):
        adapter = SimpleNamespace(provider='test_bank', checkout_enabled=True, retries_creation=True,
                                  create_invoice=AsyncMock(side_effect=GatewayUnavailable()),
                                  lookup_invoice=AsyncMock())
        self.payments = Payments(self.config, self.shop, bank_adapter=adapter)
        await self.db.register(202)
        order = await self.shop.create_order(202, 1, adapter.provider)
        with self.assertRaises(GatewayUnavailable):
            await self.payments.create_external(order)
        recorded = await self.shop.order(order['id'])
        self.assertTrue(recorded['invoice_sending_at'])
        self.assertEqual(recorded['external_id'], '')

        adapter.checkout_enabled = False
        paid = BankInvoice(order['id'], 'bank-recovered', order['amount_rub'] * 100, 'RUB', 'paid')
        adapter.lookup_invoice.return_value = paid
        await reconcile_external(self.config, self.db, self.payments)
        self.assertEqual((await self.shop.order(order['id']))['status'], 'paid')
        purchase = (await self.shop.purchases(202))[0]
        self.assertEqual(len(await self.shop.purchase_grants(purchase['id'])), 4)

        adapter.lookup_invoice.return_value = replace(paid, status='refunded')
        await self.db.execute('UPDATE orders SET reconcile_at=NULL WHERE id=?', (order['id'],))
        await reconcile_external(self.config, self.db, self.payments)
        self.assertEqual((await self.shop.order(order['id']))['status'], 'refunded')
        expired = await self.db.read('SELECT expires_at FROM purchases WHERE id=?', (purchase['id'],))
        self.assertLessEqual(expired['expires_at'], now())

    async def test_merchant001_checkout_and_webhook_after_switching_back_to_cactuspay(self):
        self.config = replace(self.config, cactuspay_token='cactus-test', merchant001_token='merchant-test')
        self.payments = Payments(self.config, self.shop)
        self.addAsyncCleanup(self.payments.close)
        self.start_dispatcher()
        await self.db.execute('UPDATE tariffs SET rub=900 WHERE id=1')
        await self.db.set_setting('partner_sbp_fee_pct', '20')
        partner_id = 505
        await self.db.register(partner_id)
        await self.db.execute('INSERT INTO partners(user_id,project_name,share_pct,created_at) VALUES(?,?,?,?)',
                              (partner_id, 'Тестовый партнёр', 80, now()))
        external_id = str(uuid4())
        checkout_url = 'https://merchant.example/checkout'
        transaction = {
            'id': external_id, 'status': 'CREATED', 'paymentUrl': checkout_url,
            'pricing': {'local': {'amount': '900.00', 'currency': 'RUB'}},
        }
        requests = []

        async def create(request):
            self.assertEqual(request.headers['Authorization'], 'Bearer merchant-test')
            payload = await request.json()
            requests.append(payload)
            self.assertEqual(payload['pricing']['local'], {'amount': 900, 'currency': 'RUB'})
            self.assertEqual(payload['selectedProvider'], {'method': 'ALL'})
            self.assertRegex(payload['clientId'], r'^[a-f0-9]{64}$')
            self.assertEqual(payload['callbackUrl'], 'https://shop.example/webhooks/payments/merchant001')
            transaction['invoiceId'] = payload['invoiceId']
            return web.json_response(transaction, status=201)

        async def get_status(request):
            self.assertEqual(request.headers['Authorization'], 'Bearer merchant-test')
            return web.json_response({'transaction': transaction})

        api = web.Application()
        api.router.add_post('/v1/transaction/merchant', create)
        api.router.add_get(f'/v1/transaction/merchant/{external_id}', get_status)
        adapter = self.payments.bank_adapters['merchant001']

        await self.click(202, 'adm:bank:select:merchant001')
        self.assertEqual(self.payments.bank_checkout_provider, 'cactuspay')
        await self.click(99, 'adm:bank:select:merchant001')
        self.assertEqual(self.payments.bank_checkout_provider, 'merchant001')
        panel = self.session.for_method('sendMessage')[-1]
        self.assertIn('Комиссия в учёте · 12%', panel.text)
        self.assertIn('Комиссия в учёте · 20%', panel.text)
        self.assertIn('Холд партнёра · 1 дн.', panel.text)
        self.session.rich_supported = True
        await self.click(99, 'adm:payments', native=True)
        rich_panel = self.session.for_method('sendRichMessage')[-1].rich_message.html
        self.assertIn('<h3>Merchant001</h3>', rich_panel)
        self.assertIn('<td>Комиссия в учёте</td><td><b>12%</b></td>', rich_panel)
        self.session.rich_supported = False
        restarted = Payments(self.config, Shop(self.db))
        await restarted.load_bank_selection()
        self.assertEqual(restarted.bank_checkout_provider, 'merchant001')
        await self.click(202, 'pay_options:1')
        self.assertEqual(self.session.for_method('sendMessage')[-1].reply_markup.inline_keyboard[0][0].callback_data,
                         'ext_pay:merchant001:1')

        async with TestServer(api) as merchant_api:
            adapter.URL = str(merchant_api.make_url('/')).rstrip('/')
            for _ in range(2):
                await self.click(202, 'ext_pay:merchant001:1')
                last_card = self.session.for_method('sendMessage')[-1]
                self.assertEqual(last_card.reply_markup.inline_keyboard[0][0].url, checkout_url)
                self.assertEqual(last_card.reply_markup.inline_keyboard[0][0].text, '💳 Открыть счёт')
                self.assertIn('Способ оплаты · <b>Карта РФ / СБП</b>', last_card.text)
                self.assertIn('Сумма к оплате · <b>900 ₽</b>', last_card.text)
                self.assertIn('На странице оплаты', last_card.text)
                self.assertNotIn('Merchant001', last_card.text)
            self.session.rich_supported = True
            await self.click(202, 'ext_pay:merchant001:1')
            rich_invoice = self.session.for_method('sendRichMessage')[-1]
            self.assertIn('<td>Способ оплаты</td><td><b>Карта РФ / СБП</b></td>', rich_invoice.rich_message.html)
            self.assertNotIn('Merchant001', rich_invoice.rich_message.html)
            self.assertEqual(rich_invoice.reply_markup.inline_keyboard[0][0].text, '💳 Открыть счёт')
            self.session.rich_supported = False
            self.assertEqual(len(requests), 1)
            order_id = requests[0]['invoiceId']
            await self.db.execute('UPDATE orders SET partner_id=? WHERE id=?', (partner_id, order_id))

            await self.click(99, 'adm:bank:select:cactuspay')
            self.assertEqual(self.payments.bank_checkout_provider, 'cactuspay')
            expires_at = in_seconds(-5)
            transaction.update(status='PENDING', expiresAt=expires_at)
            await self.click(202, f'check:{order_id}')
            expired_card = self.session.for_method('sendMessage')[-1]
            self.assertIn('Срок счёта истёк', expired_card.text)
            self.assertFalse(any(button.url for row in expired_card.reply_markup.inline_keyboard for button in row))
            self.assertEqual((await self.shop.order(order_id))['expires_at'], expires_at)

            event = {'status': 'CONFIRMED', 'transaction': {'id': external_id, 'status': 'CONFIRMED'}}
            signature = hashlib.sha256(f'{external_id}merchant-test'.encode()).hexdigest()
            async with TestClient(TestServer(make_app(self.config, self.shop, self.payments))) as client:
                route = '/webhooks/payments/merchant001'
                self.assertEqual((await client.post(route, json=event)).status, 401)
                transaction['status'] = 'PAID'
                headers = {'X-Signature': signature}
                self.assertEqual((await client.post(route, json=event, headers=headers)).status, 503)
                transaction['status'] = 'CONFIRMED'
                transaction['pricing']['local']['amount'] = '899.00'
                self.assertEqual((await client.post(route, json=event, headers=headers)).status, 503)
                self.assertEqual((await self.shop.order(order_id))['status'], 'pending')
                transaction['pricing']['local']['amount'] = '900.00'
                for _ in range(2):
                    self.assertEqual((await client.post(route, json=event, headers=headers)).status, 200)

        order = await self.shop.order(order_id)
        self.assertEqual((order['status'], order['fee_pct'], order['net_rub'], order['partner_rub']),
                         ('paid', 12.0, 792.0, 633.6))
        self.assertEqual(datetime.fromisoformat(order['partner_available_at']) - datetime.fromisoformat(order['paid_at']),
                         timedelta(days=1))
        self.assertEqual(len(await self.shop.purchases(202)), 1)
        balance = await partner_balance(self.db, partner_id)
        self.assertEqual((balance['earned_rub'], balance['hold_rub'], balance['available_rub']), (633.6, 633.6, 0.0))
        pnl = await owner_pnl_summary(self.db, None)
        self.assertEqual((pnl['partners_net_rub'], pnl['owner_from_partners_rub'], pnl['all_hold_rub'],
                          pnl['all_due_rub'], pnl['all_debt_rub']), (792.0, 158.4, 633.6, 0.0, 633.6))
        [report] = await partners_report(self.db, None)
        self.assertEqual((report['hold_rub'], report['due_rub']), (633.6, 0.0))
        await self.db.set_setting('partner_merchant001_fee_pct', '10')
        with patch('aurora_bot.analytics.now', return_value=order['partner_available_at']):
            balance = await partner_balance(self.db, partner_id)
            pnl = await owner_pnl_summary(self.db, None)
        self.assertEqual((balance['hold_rub'], balance['available_rub']), (0.0, 633.6))
        self.assertEqual((pnl['partners_net_rub'], pnl['all_hold_rub'], pnl['all_due_rub']), (792.0, 0.0, 633.6))

    async def test_merchant001_expired_checkout_stays_visible_during_api_timeout(self):
        self.config = replace(self.config, merchant001_token='merchant-test')
        self.payments = Payments(self.config, self.shop)
        self.start_dispatcher()
        await self.db.register(202)
        order = await self.shop.create_order(202, 1, 'merchant001')
        order_id = order['id']
        external_id = str(uuid4())
        self.assertTrue(await self.shop.set_external(order_id, 'merchant001', external_id,
                                                     'https://merchant.example/checkout'))
        adapter = self.payments.bank_adapters['merchant001']
        with patch.object(adapter, 'api', new_callable=AsyncMock) as api:
            api.side_effect = TimeoutError()
            await self.click(202, f'check:{order_id}')
            self.assertIn('Касса сейчас не отвечает', self.session.for_method('sendMessage')[-1].text)

            expires_at = in_seconds(-5)
            transaction = {
                'id': external_id, 'invoiceId': order_id, 'status': 'PENDING',
                'pricing': {'local': {'amount': order['amount_rub'], 'currency': 'RUB'}},
                'expiresAt': None, 'expiredAt': expires_at,
            }
            api.side_effect = None
            api.return_value = {'status': 'PENDING', 'transaction': transaction}
            await self.click(202, f'check:{order_id}')
            self.assertEqual((await self.shop.order(order_id))['expires_at'], expires_at)

            api.side_effect = TimeoutError()
            await self.click(202, f'check:{order_id}')
            card = self.session.for_method('sendMessage')[-1]
            self.assertIn('Срок счёта истёк', card.text)
            self.assertFalse(any(button.url for row in card.reply_markup.inline_keyboard for button in row))

            transaction.update(status='EXPIRED', expiredAt=None)
            api.side_effect = None
            api.return_value = {'status': 'EXPIRED', 'transaction': transaction}
            await self.click(202, f'check:{order_id}')
            self.assertIn('Срок счёта истёк', self.session.for_method('sendMessage')[-1].text)
            self.assertEqual((await self.shop.order(order_id))['status'], 'expired')
            self.assertFalse(await self.shop.purchases(202))

    async def test_merchant001_worker_recovers_by_invoice_id_without_retrying_creation(self):
        self.config = replace(self.config, cactuspay_token='cactus-test', merchant001_token='merchant-test')
        self.payments = Payments(self.config, self.shop)
        await self.payments.configure_bank('merchant001')
        await self.db.register(202)
        order = await self.shop.create_order(202, 1, 'merchant001')
        adapter = self.payments.bank_adapters['merchant001']
        with patch.object(adapter, 'api', new_callable=AsyncMock) as api:
            api.side_effect = GatewayUnavailable()
            with self.assertRaises(GatewayUnavailable):
                await self.payments.create_external(order)
            self.assertTrue((await self.shop.order(order['id']))['invoice_sending_at'])

            provider_id = str(uuid4())
            api.reset_mock(side_effect=True)
            api.return_value = {
                'id': provider_id, 'invoiceId': order['id'], 'status': 'CREATED',
                'pricing': {'local': {'amount': order['amount_rub'], 'currency': 'RUB'}},
            }
            with self.assertRaises(GatewayUnavailable):
                await self.payments.create_external(order)
            api.assert_awaited_once_with('GET', f'/v1/transaction/merchant/invoiceid/{order["id"]}')
            self.assertEqual((await self.shop.order(order['id']))['status'], 'pending')

            await self.payments.configure_bank('cactuspay')
            api.reset_mock(side_effect=True)
            api.return_value = {
                'id': provider_id, 'invoiceId': order['id'], 'status': 'CONFIRMED',
                'pricing': {'local': {'amount': order['amount_rub'], 'currency': 'RUB'}},
            }
            await reconcile_external(self.config, self.db, self.payments)
            api.assert_awaited_once_with('GET', f'/v1/transaction/merchant/invoiceid/{order["id"]}')
        self.assertEqual((await self.shop.order(order['id']))['status'], 'paid')
        self.assertEqual(len(await self.shop.purchases(202)), 1)

    async def test_forwarded_channel_binding_and_join_with_shared_link(self):
        self.start_dispatcher()
        shared = 'https://t.me/+sharedProduct'
        await self.db.execute("UPDATE tariffs SET delivery_urls=?,duration_days=0 WHERE id=3", (f'["{shared}"]',))
        await self.db.register(204)
        await self.db.register(206)
        old_paid = await self.shop.create_order(204, 3, 'stars')
        await self.shop.settle_stars(old_paid['id'], 204, old_paid['amount_stars'], 'old-shared-product')
        old_pending = await self.shop.create_order(206, 3, 'stars')

        await self.click(99, 'adm:greetadd')
        await self.forward_channel_photo(-100710)
        self.assertIsNotNone(await self.db.read('SELECT 1 FROM welcome_channels WHERE chat_id=-100710'))
        await self.click(99, 'adm:tf:2:delivery')
        await self.forward_channel_photo(-100710)
        self.assertEqual((await self.shop.get_tariff(2))['channel_ids'], '-100710')
        buyer_link_button = next(
            button for row in self.session.for_method('sendMessage')[-1].reply_markup.inline_keyboard
            for button in row if button.text == '🔗 Ссылка покупателю'
        )
        await self.click(99, buyer_link_button.callback_data)
        await self.feed(message=self.message(99, text=shared))
        await self.db.set_setting('greeting_enabled', '1')
        await self.db.register(202)
        order = await self.shop.create_order(202, 2, 'stars')
        await self.shop.settle_stars(order['id'], 202, order['amount_stars'], 'shared-product')
        await self.access.provision(self.bot)
        self.assertEqual((await self.shop.statistics())['grants'], 2)
        self.assertFalse(self.session.for_method('createChatInviteLink'))
        delivery = self.session.for_method('sendMessage')[-1]
        self.assertEqual(delivery.reply_markup.inline_keyboard[0][0].url, shared)
        await self.join(202, -100710, shared, creator_id=99)
        self.assertEqual(self.session.for_method('approveChatJoinRequest')[-1].user_id, 202)
        self.assertFalse(self.session.for_method('sendPhoto'))
        await self.join(203, -100710, shared, creator_id=99)
        self.assertEqual(self.session.for_method('sendPhoto')[-1].chat_id, 203)
        self.assertEqual(self.session.for_method('declineChatJoinRequest')[-1].user_id, 203)
        await self.shop.refund_stars('shared-product', order['amount_stars'])
        await self.join(202, -100710, shared)
        self.assertEqual(self.session.for_method('declineChatJoinRequest')[-1].user_id, 202)
        await self.join(204, -100710, shared)
        self.assertEqual(self.session.for_method('approveChatJoinRequest')[-1].user_id, 204)
        self.assertTrue(await self.shop.authorize_stars(
            old_pending['id'], 206, old_pending['amount_stars'], 'pending-shared-product',
        ))
        await self.shop.settle_stars(old_pending['id'], 206, old_pending['amount_stars'], 'new-shared-product')
        await self.join(206, -100710, shared)
        self.assertEqual(self.session.for_method('approveChatJoinRequest')[-1].user_id, 206)

        await self.click(99, 'adm:newt')
        for value in ('New forwarded product', 'Description', '250', '500', '5'):
            await self.feed(message=self.message(99, text=value))
        await self.forward_channel_photo(-100711)
        draft = await self.db.read("SELECT * FROM tariffs WHERE title='New forwarded product'")
        self.assertEqual((draft['channel_ids'], draft['active']), ('-100711', 0))

    async def test_buyer_link_on_unbound_product_waits_for_forwarded_channel(self):
        self.start_dispatcher()
        invite = 'https://t.me/+buyerLink'
        await self.click(99, 'adm:tf:4:buyer_link')
        await self.feed(message=self.message(99, text=invite))
        self.assertEqual((await self.shop.get_tariff(4))['delivery_urls'], '[]')
        self.assertIsNone(await self.db.read('SELECT 1 FROM product_channel_links WHERE url=?', (invite,)))
        await self.forward_channel_photo(-100714)
        tariff = await self.shop.get_tariff(4)
        self.assertEqual((tariff['channel_ids'], tariff['delivery_urls']), ('-100714', '[]'))
        shared = await self.db.read('SELECT url FROM product_channel_links WHERE chat_id=-100714')
        self.assertEqual(shared['url'], invite)

        await self.click(99, 'adm:tf:4:buyer_link')
        await self.feed(message=self.message(99, text='-'))
        self.assertEqual((await self.shop.get_tariff(4))['channel_ids'], '-100714')
        self.assertIsNone(await self.db.read('SELECT 1 FROM product_channel_links WHERE chat_id=-100714'))

    async def test_no_channel_checkout_with_hidden_contacts_and_campaign_conversion(self):
        self.start_dispatcher()
        await self.db.set_setting('support_url', 'https://t.me/hiddensupport')
        await self.db.set_setting('partnership_contact', '@hiddenmanager')
        await self.click(99, 'adm:reviews:1')
        await self.click(99, 'adm:contacts:0')
        await self.click(202, 'help_menu')
        help_markup = str(self.session.for_method('sendMessage')[-1].reply_markup)
        self.assertNotIn('hiddensupport', help_markup)
        self.assertNotIn('partnership', help_markup)
        self.assertNotIn('contact:reviews', help_markup)
        await self.click(202, 'partnership')
        self.assertTrue(self.session.for_method('answerCallbackQuery')[-1].show_alert)

        await self.click(99, 'adm:tf:1:delivery')
        await self.feed(message=self.message(99, text='-'))
        self.assertEqual((await self.shop.get_tariff(1))['allow_no_channel'], 1)
        await self.feed(message=self.message(202, text='/start'))
        touch_id, markup = await prepare_campaign(self.db, 202, 'cart', kb((cb('Open', 'tariff:1'),)))
        await campaign_delivered(self.db, touch_id)
        tracked_cb = markup.inline_keyboard[0][0].callback_data
        await self.click(203, tracked_cb)
        self.assertTrue(self.session.for_method('answerCallbackQuery')[-1].show_alert)
        await self.click(202, tracked_cb)
        self.assertIn('pay_options:1', str(self.session.for_method('sendMessage')[-1].reply_markup))
        await self.click(202, 'pay_options:1')
        invoice = self.session.for_method('createInvoiceLink')[-1]
        amount = invoice.prices[0].amount
        await self.feed(pre_checkout_query={'id': 'no-channel', 'from': self.user(202), 'currency': 'XTR',
                                           'total_amount': amount, 'invoice_payload': invoice.payload})
        self.assertTrue(self.session.for_method('answerPreCheckoutQuery')[-1].ok)
        await self.shop.settle_stars(invoice.payload, 202, amount, 'no-channel')
        await self.access.provision(self.bot)
        self.assertFalse(self.session.for_method('createChatInviteLink'))
        self.assertIn('Покупка подтверждена', self.session.for_method('sendMessage')[-1].text)
        self.assertEqual(await campaign_summary(self.db, 7), [
            {'campaign': 'cart', 'sent': 1, 'clicked': 1, 'buyers': 1, 'orders': 1, 'stars': amount, 'rub': 0, 'rub_net': 0},
        ])
        await self.click(99, 'adm:campaigns:7')
        self.assertIn('Купили 1 (100,0%', self.session.for_method('sendMessage')[-1].text)
        await self.click(99, 'adm:stats:7')
        self.assertIn('Запустили бота · <b>1</b>', self.session.for_method('sendMessage')[-1].text)
        await self.shop.refund_stars('no-channel', amount)
        self.assertEqual((await campaign_summary(self.db, 7))[0]['buyers'], 0)

        external_id = (await self.shop.create_order(202, 1, '2328'))['id']
        await self.db.execute(
            'INSERT INTO campaign_orders(order_id,touch_id,clicked_at) VALUES(?,?,?)', (external_id, touch_id, now()),
        )
        await self.db.execute("UPDATE orders SET status='paid',paid_at=?,amount_rub=190 WHERE id=?", (now(), external_id))
        external_report = (await campaign_summary(self.db, 7))[0]
        self.assertEqual((external_report['buyers'], external_report['orders'], external_report['rub']), (1, 1, 190))

    async def test_start_menu_promo_and_repeat_tariff_view(self):
        self.start_dispatcher()
        await self.db.set_setting('project_name', 'Test & Club')
        await self.db.set_setting('reviews_visible', '1')
        await self.db.execute("UPDATE tariffs SET description='Тариф в {project_name}' WHERE id=5")
        for uid, command in ((301, '/start'), (302, '/start g_test')):
            with self.subTest(command=command):
                await self.feed(message=self.message(uid, text=command))
                if command == '/start':
                    home = self.session.for_method('sendMessage')[-1].reply_markup
                    self.assertEqual(home.inline_keyboard[0][0].callback_data, 'catalog')
                    await self.click(uid, 'catalog')
                catalog = self.session.for_method('sendMessage')[-1]
                self.assertEqual(catalog.reply_markup.inline_keyboard[0][0].callback_data, 'tariff:5')
                await self.db.execute(
                    'UPDATE users SET view_reminder_sent=1, view_reminder_sent_at=? WHERE user_id=?',
                    (in_seconds(-60), uid),
                )
                count = len(self.session.for_method('sendMessage'))
                await self.click(uid, 'tariff:5')
                messages = [msg for msg in self.session.for_method('sendMessage')[count:]
                            if msg.text != 'Меню обновлено.']
                self.assertEqual(len(messages), 1)
                self.assertIn('Test &amp; Club', messages[0].text)
                self.assertNotIn('{project_name}', messages[0].text)
                self.assertEqual((await self.shop.profile(uid))['view_reminder_sent'], 1)

        await self.feed(message=self.message(301, text=MENU_CATALOG))
        self.assertEqual(self.session.for_method('sendMessage')[-1].reply_markup.inline_keyboard[0][0].callback_data,
                         'tariff:5')
        await self.feed(message=self.message(301, text='💬 Помощь / Отзывы'))
        markup = self.session.for_method('sendMessage')[-1].reply_markup
        self.assertIn(['promo', 'profile'], [[button.callback_data for button in row] for row in markup.inline_keyboard])
        await self.click(301, 'promo')
        self.assertIn('Активация промокода', self.session.for_method('sendMessage')[-1].text)
        message_count = len(self.session.for_method('sendMessage'))
        callback_count = len(self.session.for_method('answerCallbackQuery'))
        premium_message = self.message(301, text='/promo')
        premium_message['from']['is_premium'] = True
        await self.feed(message=premium_message)
        self.assertEqual(len(self.session.for_method('sendMessage')), message_count + 1)
        self.assertEqual(len(self.session.for_method('answerCallbackQuery')), callback_count)
        self.assertEqual((await self.shop.profile(301))['is_premium'], 1)
        await self.feed(message=self.message(301, text='/profile'))
        self.assertEqual((await self.shop.profile(301))['is_premium'], 0)
        await self.feed(message=self.message(301, text='⭐ Отзывы и обновления'))
        markup = self.session.for_method('sendMessage')[-1].reply_markup
        self.assertEqual([[button.callback_data for button in row] for row in markup.inline_keyboard], [['catalog']])

    async def test_paid_channel_greeting_explains_access_before_decline(self):
        self.start_dispatcher()
        await self.db.set_setting('greeting_enabled', '1')
        await self.join(301, -1001)
        greeting = self.session.for_method('sendPhoto')[-1]
        self.assertIn('выдаётся после оплаты', greeting.caption)
        self.assertNotIn('принята', greeting.caption)
        self.assertEqual(self.session.for_method('declineChatJoinRequest')[-1].user_id, 301)

    async def test_reviews_visibility_changes_menus_and_disables_old_callbacks(self):
        self.start_dispatcher()
        reviews_url = 'https://t.me/test_reviews'
        await self.db.set_setting('reviews_url', reviews_url)
        self.assertEqual((await self.db.setting('reviews_visible'))['value'], '0')
        await self.feed(message=self.message(202, text='/start'))
        await self.click(202, 'help_menu')
        self.assertNotIn(reviews_url, str(self.session.for_method('sendMessage')[-1].reply_markup))
        await self.feed(message=self.message(202, text=MENU_INFO))
        markup = self.session.for_method('sendMessage')[-1].reply_markup
        self.assertEqual([[button.callback_data for button in row] for row in markup.inline_keyboard], [['catalog']])
        await self.feed(message=self.message(202, text='/start terms'))
        self.assertNotIn('Отзывы', self.session.for_method('sendMessage')[-1].text)

        await self.click(202, 'adm:reviews:1')
        self.assertEqual((await self.db.setting('reviews_visible'))['value'], '0')
        await self.click(99, 'adm:reviews:1')
        await self.feed(message=self.message(202, text=MENU_HELP))
        help_page = self.session.for_method('sendMessage')[-1]
        self.assertIn(reviews_url, str(help_page.reply_markup))
        await self.feed(message=self.message(202, text=MENU_INFO))
        self.assertIn(reviews_url, str(self.session.for_method('sendMessage')[-1].reply_markup))
        await self.click(202, 'contact:reviews')
        self.assertIn(reviews_url, str(self.session.for_method('sendMessage')[-1].reply_markup))

        await self.click(99, 'adm:reviews:0')
        await self.feed(message=self.message(202, text=MENU_HELP))
        help_page = self.session.for_method('sendMessage')[-1]
        self.assertNotIn(reviews_url, str(help_page.reply_markup))
        for previous_button in ('contact:reviews', 'review_view:0'):
            await self.click(202, previous_button)
            self.assertEqual(self.session.for_method('answerCallbackQuery')[-1].text, 'Раздел временно недоступен.')
        await self.click(99, 'adm:rpush:blastgo:0:all')
        self.assertTrue(self.session.for_method('answerCallbackQuery')[-1].show_alert)

    async def test_main_menu_only_uses_the_persistent_text_button(self):
        self.start_dispatcher()
        await self.feed(message=self.message(202, text='/profile'))
        keyboard_message, profile = self.session.for_method('sendMessage')
        self.assertIsInstance(keyboard_message.reply_markup, ReplyKeyboardMarkup)
        self.assertTrue(keyboard_message.reply_markup.is_persistent)
        [[home_button]] = keyboard_message.reply_markup.keyboard
        self.assertEqual(home_button.model_dump(exclude_none=True), {'text': MENU_HOME})
        self.assertIn('accesses', str(profile.reply_markup))
        self.assertNotIn(MENU_HOME, str(profile.reply_markup))

        await self.feed(message=self.message(202, text=home_button.text))
        home = self.session.for_method('sendMessage')[-1]
        self.assertEqual(home.reply_markup.inline_keyboard[0][0].callback_data, 'catalog')
        await self.feed(message=self.message(202, text='/start'))
        self.assertTrue(self.session.for_method('sendMessage')[-2].reply_markup.is_persistent)

        await self.db.set_setting('reviews_visible', '1')
        await self.db.set_setting('reviews_url', 'https://t.me/test_reviews')
        routes = ((202, 'catalog', 'help_menu', 'info', 'stats', 'contact:reviews'),
                  (99, 'adm:stats', 'adm:orders', 'adm:settings', 'adm:media', 'adm:audit', 'adm:lookuporder'))
        for uid, *callbacks in routes:
            for callback in callbacks:
                with self.subTest(callback=callback):
                    await self.click(uid, callback)
                    markup = self.session.for_method('sendMessage')[-1].reply_markup
                    buttons = [button for row in markup.inline_keyboard for button in row] if markup else []
                    self.assertNotIn('home', [button.callback_data for button in buttons])
                    self.assertNotIn('adm:home', [button.callback_data for button in buttons])

    async def test_help_visibility_toggle_from_admin_updates_menus_and_routes(self):
        self.start_dispatcher()
        await self.db.set_setting('partnership_contact', '@help_mgr')
        self.assertEqual((await self.db.setting('help_visible'))['value'], '1')

        # Initial /start sends the home card. The first navigation installs the bottom menu.
        await self.feed(message=self.message(202, text='/start'))
        home, = self.session.for_method('sendMessage')
        rows = home.reply_markup.inline_keyboard
        self.assertEqual([[button.callback_data for button in row] for row in rows],
                         [['catalog'], ['profile', 'help_menu'], ['info'], ['stats']])
        self.assertEqual(rows[0][0].text, '📱 Посмотреть архивы')
        self.assertEqual(rows[0][0].style, 'primary')
        self.assertTrue(all(button.style is None for row in rows[2:] for button in row))
        await self.click(202, 'catalog')
        menu_message = self.session.for_method('sendMessage')[-2]
        self.assertIsInstance(menu_message.reply_markup, ReplyKeyboardMarkup)
        self.assertEqual([[b.text for b in row] for row in menu_message.reply_markup.keyboard], [[MENU_HOME]])

        # Admin screens reflect open state and expose hide buttons in both settings and section card
        await self.click(99, 'adm:home')
        self.assertIn('Помощь · <b>открыта</b>', self.session.for_method('sendMessage')[-1].text)
        await self.click(99, 'adm:settings')
        self.assertIn('adm:help:0', str(self.session.for_method('sendMessage')[-1].reply_markup))
        await self.click(99, 'adm:section:help')
        help_card = self.session.for_method('sendMessage')[-1]
        self.assertIn('открыт', help_card.text)
        self.assertIn('adm:section_help:0', str(help_card.reply_markup))

        # Non-admin cannot toggle help visibility
        await self.click(202, 'adm:help:0')
        await self.click(202, 'adm:section_help:0')
        self.assertEqual((await self.db.setting('help_visible'))['value'], '1')

        # Admin hides Help from settings
        await self.click(99, 'adm:help:0')
        self.assertEqual((await self.db.setting('help_visible'))['value'], '0')
        settings_screen = self.session.for_method('sendMessage')[-1]
        self.assertIn('adm:help:1', str(settings_screen.reply_markup))

        # Admin sections list & home screen show hidden status; admin preview still works
        await self.click(99, 'adm:home')
        self.assertIn('Помощь · <b>скрыта</b>', self.session.for_method('sendMessage')[-1].text)
        await self.click(99, 'adm:sections')
        self.assertIn('скрыт', str(self.session.for_method('sendMessage')[-1].reply_markup))
        await self.click(99, 'adm:spreview:help')
        self.assertIn('Частые вопросы', self.session.for_method('sendMessage')[-1].text)

        # Cached user tapping old Help button receives updated menu (no Help) + hidden notice
        await self.feed(message=self.message(202, text=MENU_HELP))
        menu_update, hidden_notice = self.session.for_method('sendMessage')[-2:]
        self.assertEqual([btn.text for btn in menu_update.reply_markup.keyboard[0]], [MENU_HOME])
        self.assertEqual(len(menu_update.reply_markup.keyboard), 1)
        self.assertIn('временно скрыт', hidden_notice.text)

        # Old inline help_menu callback is rejected with alert
        await self.click(202, 'help_menu')
        cb_ans = self.session.for_method('answerCallbackQuery')[-1]
        self.assertEqual(cb_ans.text, 'Раздел временно недоступен.')
        self.assertTrue(cb_ans.show_alert)

        # Legal & partnership screens omit 'help_menu' back button and menu reference while Help is hidden
        await self.feed(message=self.message(202, text='/terms'))
        terms_msg = self.session.for_method('sendMessage')[-1]
        self.assertIn('/paysupport', terms_msg.text)
        self.assertNotIn('в нижнем меню бота', terms_msg.text)
        self.assertIsNone(terms_msg.reply_markup)

        await self.click(202, 'partnership')
        self.assertNotIn('help_menu', str(self.session.for_method('sendMessage')[-1].reply_markup))

        # New /start also omits Help button while hidden
        await self.feed(message=self.message(303, text='/start'))
        settings_303 = await project_menu_settings(self.db, 303)
        self.assertFalse(settings_303['show_help'])

        # Admin re-opens Help from the help section card
        await self.click(99, 'adm:section_help:1')
        self.assertEqual((await self.db.setting('help_visible'))['value'], '1')
        reopened_card = self.session.for_method('sendMessage')[-1]
        self.assertIn('открыт', reopened_card.text)
        self.assertIn('adm:section_help:0', str(reopened_card.reply_markup))

        # User interaction refreshes menu with Help restored and Help screen works again
        await self.feed(message=self.message(202, text=MENU_HELP_SIMPLE))
        menu_restored, help_page = self.session.for_method('sendMessage')[-2:]
        self.assertEqual(
            [btn.text for btn in menu_restored.reply_markup.keyboard[0]],
            [MENU_HOME],
        )
        self.assertIn('Частые вопросы', help_page.text)
        await self.feed(message=self.message(202, text='/terms'))
        self.assertIn('help_menu', str(self.session.for_method('sendMessage')[-1].reply_markup))

    async def test_owner_experiment_invite_and_full_funnel_use_live_dispatcher_routes(self):
        self.start_dispatcher()
        await self.db.set_setting('greeting_enabled', '1')
        await self.db.execute("""INSERT INTO welcome_channels(chat_id,title,owner_type,is_admin,can_invite,enabled)
            VALUES(-100900,'Owner channel','owner',1,1,1)""")
        await self.feed(message=self.message(404, text='/start'))
        await self.click(202, 'adm:experiment:layout:start')
        self.assertIsNone(await self.db.read('SELECT id FROM sales_experiments'))
        await self.click(99, 'adm:experiment:layout:start')
        await self.click(99, 'adm:experiment:layout:start')
        experiment = await self.db.read("SELECT * FROM sales_experiments WHERE kind='layout'")
        await self.click(99, 'adm:trafficinvite:7:-100900')
        await self.feed(message=self.message(99, text='Campaign A'))
        invite, = self.session.for_method('createChatInviteLink')
        self.assertEqual((invite.chat_id, invite.name, invite.creates_join_request), (-100900, 'Campaign A', True))
        await self.join(202, -100900, 'https://t.me/+test--100900', invite_label='Campaign A')
        event = await self.db.read('SELECT * FROM greeting_events WHERE user_id=202')
        self.assertRegex(event['invite_source'], r'^[a-f0-9]{24}$')
        self.assertEqual((event['invite_label'], event['is_paid_entry']), ('Campaign A', 0))
        await self.feed(message=self.message(202, text=f"/start g_{event['id']}"))
        await self.feed(message=self.message(404, text='/start'))
        assignment, = await self.db.read('SELECT * FROM sales_experiment_members', many=True)
        self.assertEqual(assignment['user_id'], 202)
        self.assertIsNotNone(assignment['exposed_at'])
        await self.click(202, 'tariff:1')
        await self.click(202, 'pay_options:1')
        order = await self.db.read('SELECT * FROM orders WHERE user_id=202')
        self.assertEqual((order['storefront_layout'], order['storefront_experiment_id']),
                         (assignment['variant'], experiment['id']))
        self.assertIsNotNone(order['invoice_shown_at'])
        await self.click(99, f"adm:experiment:layout:stop:{experiment['id']}")
        self.assertTrue(await self.shop.settle_stars(order['id'], 202, order['amount_stars'], 'layout-test'))
        await maintain_access(self.bot, self.db, self.access)
        self.assertEqual((await owner_sales_funnel(self.db, 7))['delivered'], 1)
        [traffic] = await traffic_revenue(self.db, 7, chat_id=-100900, invite_source=event['invite_source'])
        self.assertEqual((traffic['requests'], traffic['buyers']), (1, 1))
        self.assertEqual((await experiment_results(self.db, experiment))[0]['measured'], 0)
        with patch('aurora_bot.owner_reports.now', return_value=in_seconds(8 * 86400)):
            [measured] = await experiment_results(self.db, experiment)
        self.assertEqual((measured['measured'], measured['buyers']), (1, 1))
        other_layout = POST_LAYOUT if assignment['variant'] == INLINE_LAYOUT else INLINE_LAYOUT
        await self.db.execute('''INSERT INTO sales_experiment_members(experiment_id,user_id,variant,assigned_at,exposed_at)
            VALUES(?,?,?,?,?)''', (experiment['id'], 505, other_layout, assignment['assigned_at'], assignment['exposed_at']))
        with patch('aurora_bot.owner_reports.now', return_value=in_seconds(8 * 86400)):
            await self.click(99, f"adm:experiment:layout:{experiment['id']}")
        self.assertIn('100,0 п. п.', self.session.for_method('sendMessage')[-1].text)
        await self.click(99, 'adm:salesflow:7')
        self.assertIn('Получили доступ · <b>1 · 100,0%</b>', self.session.for_method('sendMessage')[-1].text)
        await self.click(99, f"adm:traffic:7:-100900:{event['invite_source']}:0")
        self.assertIn('Campaign A', self.session.for_method('sendMessage')[-1].text)
        await self.click(99, 'adm:issues')
        self.assertIn('Что проверить', self.session.for_method('sendMessage')[-1].text)
        failed = await self.shop.create_order(404, 1, '2328')
        await record_invoice_failure(self.db, failed['id'], 'rejected')
        await self.click(99, 'adm:issues:invoice:0')
        queue = self.session.for_method('sendMessage')[-1]
        self.assertIn(f"adm:order:{failed['id']}", str(queue.reply_markup))
        await self.click(99, f"adm:order:{failed['id']}")
        self.assertIn('Создание отклонено', self.session.for_method('sendMessage')[-1].text)

    async def test_switch_storefront_preserves_native_tables_colors_and_order_attribution(self):
        self.start_dispatcher()
        self.session.middleware(embed_post_buttons)
        self.session.rich_supported = True
        self.session.rich_drafts_supported = True
        await self.db.set_setting('catalog', media_id='catalog-cover', media_type='photo')

        await self.click(202, 'adm:layout:post')
        self.assertEqual((await self.db.setting(LAYOUT_SETTING))['value'], INLINE_LAYOUT)
        await self.click(202, 'catalog')
        catalog = self.session.for_method('sendRichMessage')[-1]
        self.assertEqual(catalog.rich_message.media[0].media.media, 'catalog-cover')
        self.assertNotIn('<tg-button', catalog.rich_message.html)
        self.assertEqual(catalog.reply_markup.inline_keyboard[0][0].style, 'primary')
        self.assertEqual(catalog.reply_markup.inline_keyboard[0][0].callback_data, 'tariff:5')

        await self.click(202, 'tariff:1')
        card = self.session.for_method('sendRichMessage')[-1]
        self.assertIn('<table bordered compact>', card.rich_message.html)
        self.assertIn('<blockquote>', card.rich_message.html)
        self.assertNotIn('<tg-button', card.rich_message.html)
        self.assertEqual(card.reply_markup.inline_keyboard[0][0].style, 'success')

        await self.click(202, 'pay_options:1')
        inline_order = await self.db.read('SELECT * FROM orders WHERE user_id=202')
        checkout = self.session.for_method('sendRichMessage')[-1]
        self.assertEqual(inline_order['storefront_layout'], INLINE_LAYOUT)
        self.assertIn('<table bordered compact>', checkout.rich_message.html)
        self.assertNotIn('<tg-button', checkout.rich_message.html)
        self.assertFalse(self.session.for_method('sendRichMessageDraft'))
        buttons = [button for row in checkout.reply_markup.inline_keyboard for button in row]
        self.assertTrue(any(button.url and button.style == 'success' for button in buttons))

        await self.click(99, 'adm:layout:post', native=True)
        admin = self.session.for_method('editMessageText')[-1]
        self.assertIsNone(admin.reply_markup)
        self.assertIn('Активно · <b>Кнопки в посте</b>', admin.rich_message.html)
        await self.click(303, 'catalog')
        post_catalog = self.session.for_method('sendRichMessage')[-1]
        self.assertIn('data="home"', post_catalog.rich_message.html)
        self.assertIsNone(post_catalog.reply_markup)
        await self.click(303, 'pay_options:1')
        post_order = await self.db.read('SELECT * FROM orders WHERE user_id=303')
        self.assertEqual(post_order['storefront_layout'], POST_LAYOUT)

        for order in (inline_order, post_order):
            await self.shop.settle_stars(order['id'], order['user_id'], order['amount_stars'], order['id'])
        summary = await storefront_conversion_summary(self.db, 7)
        for layout in (INLINE_LAYOUT, POST_LAYOUT):
            self.assertEqual((summary[layout]['visitors'], summary[layout]['visitor_buyers'],
                              summary[layout]['checkout_buyers'], summary[layout]['paid_orders']), (1, 1, 1, 1))
        await self.click(99, 'adm:layoutstats:7:all', native=True)
        report = self.session.for_method('editMessageText')[-1].rich_message.html
        self.assertIn('Классические инлайн-кнопки', report)
        self.assertIn('Кнопки в посте', report)
        self.assertIn('100,0%', report)
        self.assertIn('<p>Весь трафик</p>', report)
        self.assertIn('data="adm:layoutstats:7:all" style="primary">Весь</tg-button>', report)
        period_rows = [re.findall(r'data="adm:layoutstats:(1|7|30|all):all"', row)
                       for row in report.split('<tg-button-row>')]
        self.assertIn(['1', '7'], period_rows)
        self.assertIn(['30', 'all'], period_rows)

        await self.click(99, 'adm:layout:inline', native=True)
        self.session.rich_supported = False
        await self.click(202, 'catalog')
        fallback = self.session.for_method('sendPhoto')[-1]
        self.assertEqual(fallback.photo, 'catalog-cover')
        self.assertEqual(fallback.reply_markup.inline_keyboard[0], catalog.reply_markup.inline_keyboard[0])

    async def test_inline_storefront_falls_back_to_table_and_offers_exit_from_empty_catalog(self):
        self.start_dispatcher()
        self.session.rich_supported = True
        await self.db.execute("UPDATE tariffs SET media_id='missing-cover', media_type='photo' WHERE id=1")
        make_request = self.session.make_request

        async def missing_cover(bot, method, timeout=None):
            if (method.__api_method__ == 'sendRichMessage' and method.rich_message.media
                    or method.__api_method__ == 'sendPhoto' and method.photo == 'missing-cover'):
                raise TelegramBadRequest(method=method, message='wrong file identifier')
            return await make_request(bot, method, timeout=timeout)

        with patch.object(self.session, 'make_request', side_effect=missing_cover):
            await self.click(202, 'tariff:1')
        card = self.session.for_method('sendRichMessage')[-1]
        self.assertIsNone(card.rich_message.media)
        self.assertIn('<td>Стоимость</td>', card.rich_message.html)
        [checkout] = card.reply_markup.inline_keyboard[0]
        self.assertEqual((checkout.callback_data, checkout.style), ('pay_options:1', 'success'))

        await self.db.execute('UPDATE tariffs SET active=0')
        await self.click(202, 'catalog')
        empty = self.session.for_method('sendRichMessage')[-1]
        self.assertIn('Каталог временно пуст', empty.rich_message.html)
        [[home]] = empty.reply_markup.inline_keyboard
        self.assertEqual(home.callback_data, 'home')

    async def test_native_cards_review_carousel_and_admin_media_upload(self):
        import asyncio
        from aurora_bot import handlers_admin as admin

        self.start_dispatcher()
        await self.db.set_setting(LAYOUT_SETTING, POST_LAYOUT)
        self.session.rich_supported = True
        self.bot.default = DefaultBotProperties(parse_mode='HTML', protect_content=True)
        self.session.middleware(embed_post_buttons)
        await self.click(99, 'adm:media')
        await self.click(99, 'adm:media:screens')
        await self.click(99, 'adm:media:sf:catalog:media')
        await self.feed(message=self.message(99, photo=[
            {'file_id': 'catalog-cover', 'file_unique_id': 'cover', 'width': 600, 'height': 200},
        ]))
        self.assertEqual((await self.db.setting('catalog'))['media_id'], 'catalog-cover')
        await self.click(99, 'adm:spreview:catalog:media')
        admin_catalog = self.session.for_method('sendRichMessage')[-1]
        self.assertEqual(admin_catalog.rich_message.media[0].media.media, 'catalog-cover')
        self.assertIn('data="adm:media:screens"', admin_catalog.rich_message.html)
        self.assertIsNone(admin_catalog.reply_markup)
        await self.click(99, 'adm:media:tariff:1')
        await self.click(99, 'adm:media:tpm:1')
        await self.feed(message=self.message(99, photo=[
            {'file_id': 'preview-cover', 'file_unique_id': 'preview', 'width': 600, 'height': 200},
        ]))
        self.assertEqual((await self.shop.get_tariff(1))['preview_media_id'], 'preview-cover')
        await self.click(99, 'adm:tpreview:1:details:media')
        admin_preview = self.session.for_method('sendRichMessage')[-1]
        self.assertIn('data="adm:media:tariff:1"', admin_preview.rich_message.html)
        await self.click(99, 'adm:spreview:profile')
        self.assertIsNone(await self.shop.profile(99))
        await self.click(99, 'adm:spreview:payment')
        self.assertFalse(self.session.for_method('createInvoiceLink'))
        await self.feed(message=self.message(202, text='/start'))
        home = self.session.for_method('sendRichMessage')[-1]
        self.assertIn('data="catalog" style="primary"', home.rich_message.html)
        self.assertNotIn('data="contact:reviews"', home.rich_message.html)
        await self.click(202, 'catalog')
        catalog = self.session.for_method('sendRichMessage')[-1]
        self.assertEqual(catalog.rich_message.media[0].media.media, 'catalog-cover')
        self.assertIn('Каталог', catalog.rich_message.html)
        await self.click(202, 'preview:1')
        preview = self.session.for_method('sendRichMessage')[-1]
        self.assertEqual(preview.rich_message.media[0].media.media, 'preview-cover')
        self.assertIn('<h2>Что внутри</h2>', preview.rich_message.html)
        self.assertEqual(preview.rich_message.html.split('<tg-button-row>')[0],
                         admin_preview.rich_message.html.split('<tg-button-row>')[0])
        await self.click(202, 'profile')
        profile = self.session.for_method('sendRichMessage')[-1].rich_message.html
        self.assertIn('<table bordered compact>', profile)
        self.assertIn('data="home">‹ Назад', profile)
        await self.click(202, 'help_menu')
        help_html = self.session.for_method('sendRichMessage')[-1].rich_message.html
        self.assertIn('<details><summary>', help_html)
        self.assertIn('data="home">‹ Назад', help_html)

        await self.click(99, 'adm:rpush:add')
        finish_album = asyncio.Event()
        receipt = admin._review_album_receipt

        async def wait_for_album(*args):
            await finish_album.wait()
            await receipt(*args)

        with patch.object(admin, '_review_album_receipt', wait_for_album):
            for n in (1, 2):
                if n == 2:
                    await self.click(99, 'adm:rpush:done')
                    self.assertTrue(self.session.for_method('answerCallbackQuery')[-1].show_alert)
                await self.feed(message=self.message(
                    99, message_id=10+n, media_group_id='reviews-test', caption=f'Отзыв {n}', photo=[
                        {'file_id': f'review-{n}', 'file_unique_id': str(n), 'width': 600, 'height': 800},
                    ]))
            finish_album.set()
            await asyncio.wait_for(admin._REVIEW_ALBUM_NOTICES[(99, 'reviews-test')][1], timeout=8)
        self.assertIn('Альбом сохранён · <b>2</b>', self.session.for_method('sendRichMessage')[-1].rich_message.html)
        await self.click(99, 'adm:rpush:done')
        for n, group in ((3, 'reviews-test'), (4, 'unrelated-album')):
            await self.feed(message=self.message(99, message_id=10+n, media_group_id=group, photo=[
                {'file_id': f'review-{n}', 'file_unique_id': str(n), 'width': 600, 'height': 800},
            ]))
        await asyncio.wait_for(admin._REVIEW_ALBUM_NOTICES[(99, 'reviews-test')][1], timeout=8)
        stored_reviews = await self.db.read('SELECT media_id FROM reviews ORDER BY id', many=True)
        self.assertEqual([item['media_id'] for item in stored_reviews], ['review-1', 'review-2', 'review-3'])
        await self.click(99, 'adm:rpush:gallery:0')
        self.assertIn('<tg-slideshow>', self.session.for_method('sendRichMessage')[-1].rich_message.html)
        self.assertEqual((await self.db.setting('reviews_visible'))['value'], '0')
        await self.click(99, 'adm:rpush:publish:1')
        await self.click(202, 'contact:reviews')
        gallery = self.session.for_method('sendRichMessage')[-1]
        self.assertIn('<tg-slideshow>', gallery.rich_message.html)
        self.assertIn('<h2>⭐ Отзывы · ', gallery.rich_message.html)
        self.assertIn('Скриншоты отзывов о проекте.', gallery.rich_message.html)
        self.assertIn('Комментарии к скриншотам', gallery.rich_message.html)
        self.assertNotIn('Листай отзывы свайпом', gallery.rich_message.html)
        self.assertEqual([item.media.media for item in gallery.rich_message.media], ['review-1', 'review-2', 'review-3'])
        self.assertIn('data="review_view:0"', gallery.rich_message.html)
        self.assertIsNone(gallery.reply_markup)
        for n in range(4, 8):
            await self.db.execute("INSERT INTO reviews(media_id,media_type,caption,active,created_at) "
                                  "VALUES(?,'photo','',1,?)", (f'review-{n}', in_seconds(0)))
        await self.click(202, 'review_gallery:1', native=True)
        last_page = self.session.for_method('editMessageText')[-1]
        self.assertIn('Подборка 2/2', last_page.rich_message.html)
        self.assertNotIn('Комментарии к скриншотам', last_page.rich_message.html)
        self.assertIn('data="review_gallery:0"', last_page.rich_message.html)
        self.assertEqual([item.media.media for item in last_page.rich_message.media], ['review-7'])

        await self.click(99, 'adm:stats:7', native=True)
        analytics = self.session.for_method('editMessageText')[-1].rich_message.html
        self.assertIn('Открывали товар или оплату</td><td><b>1 · 100,0%', analytics)

    async def test_checkout_streams_details_before_publishing_payment_buttons(self):
        self.start_dispatcher()
        await self.db.set_setting(LAYOUT_SETTING, POST_LAYOUT)
        self.session.rich_supported = True
        self.session.rich_drafts_supported = True
        self.bot.default = DefaultBotProperties(parse_mode='HTML', protect_content=True)
        url = 'https://t.me/CryptoBot?start=test-invoice'

        for callback, price_label in (('pay_options:1', 'К оплате'), ('ext_pay:cryptopay:1', 'Сумма к оплате')):
            with self.subTest(callback=callback), patch.object(type(self.payments), 'crypto_enabled', True), \
                 patch.object(self.payments, 'create_external', new=AsyncMock(return_value=('crypto-1', url))):
                start = len(self.session.calls)
                await self.click(202, callback, native=True)
                posts = [method for method in self.session.calls[start:] if method.__api_method__ in (
                    'sendRichMessageDraft', 'sendRichMessage', 'editMessageText',
                )]
                first, second, final = posts
                self.assertEqual([p.__api_method__ for p in posts], [
                    'sendRichMessageDraft', 'sendRichMessageDraft', 'sendRichMessage',
                ])
                self.assertEqual(first.draft_id, second.draft_id)
                self.assertGreater(first.draft_id, 0)
                self.assertNotIn(price_label, first.rich_message.html)
                self.assertIn(price_label, second.rich_message.html)
                self.assertNotIn('<tg-button', first.rich_message.html + second.rich_message.html)
                self.assertIn('<tg-button-row>', final.rich_message.html)
                self.assertEqual(self.session.prepare_value(final.protect_content, self.bot, {}), 'true')
                if callback.startswith('ext_pay:'):
                    self.assertIn(url, final.rich_message.html)
                    self.assertIn('data="check:', final.rich_message.html)
                else:
                    invoice = self.session.for_method('createInvoiceLink')[-1]
                    self.assertIn(f'https://t.me/$invoice-{invoice.payload}', final.rich_message.html)

        self.session.rich_drafts_supported = False
        await self.click(202, 'pay_options:1', native=True)
        self.assertEqual(self.session.calls[-1].__api_method__, 'editMessageText')
        self.assertIn('<tg-button-row>', self.session.calls[-1].rich_message.html)
        self.assertEqual(len(self.session.for_method('createInvoiceLink')), 1)

    async def test_catalog_uses_configured_order_and_shows_the_description_above_prices(self):
        self.start_dispatcher()
        await self.db.set_setting(LAYOUT_SETTING, POST_LAYOUT)
        self.session.rich_supported = True
        await self.db.set_setting('catalog_order', '5,4,1,2,3')
        await self.db.execute(
            "UPDATE tariffs SET rub=900,stars=450,description='Четыре раздела',channel_ids='-1005' WHERE id=5"
        )
        await self.feed(message=self.message(202, text='/start'))
        await self.click(202, 'catalog')
        catalog_message = self.session.for_method('sendRichMessage')[-1]
        catalog = catalog_message.rich_message.html
        self.assertEqual(re.findall(r'data="tariff:(\d+)"', catalog), ['5', '4', '1', '2', '3'])
        self.assertIn('data="tariff:5" style="primary"', catalog)
        self.assertNotIn('₽', catalog)
        self.assertNotIn('450 ⭐', catalog)
        self.assertIsNone(catalog_message.reply_markup)
        self.assertTrue(catalog.endswith(
            '<tg-button-row><tg-button type="callback_data" data="home">‹ Назад</tg-button></tg-button-row>'
        ))
        await self.click(202, 'home')
        home = self.session.for_method('sendRichMessage')[-1].rich_message.html
        self.assertIn('data="catalog" style="primary">📱 Посмотреть архивы', home)

        await self.click(202, 'tariff:5')
        card = self.session.for_method('sendRichMessage')[-1].rich_message.html
        self.assertIn('<p>Четыре раздела</p>', card)
        self.assertNotIn('<details', card)
        self.assertIn('data="pay_options:5" style="success">💳 Получить доступ', card)
        self.assertLess(card.index('Четыре раздела'), card.index('<table'))
        self.assertIn('900 ₽', card)
        self.assertIn('450 ⭐', card)

        order = await self.shop.create_order(202, 1, 'stars')
        self.assertTrue(await self.shop.settle_stars(order['id'], 202, order['amount_stars'], 'catalog-upgrade'))
        await self.click(202, 'catalog')
        buyer_catalog = self.session.for_method('sendRichMessage')[-1].rich_message.html
        self.assertRegex(buyer_catalog, r'data="tariff:5"[^>]*>⚡ Апгрейд до ')
        self.assertNotIn('₽', buyer_catalog)
        self.assertNotIn('up_pay_options:', buyer_catalog)

        await self.click(202, 'tariff:5')
        upgrade_card = self.session.for_method('sendRichMessage')[-1].rich_message.html
        self.assertIn('up_pay_options:5', upgrade_card)
        self.assertIn('710 ₽', upgrade_card)

        await self.db.execute("UPDATE tariffs SET rub=600,stars=300 WHERE id=1")
        await self.click(303, 'tariff:1')
        comparison_card = self.session.for_method('sendRichMessage')[-1].rich_message.html
        body, buttons = comparison_card.split('<tg-button-row>', 1)
        self.assertNotIn('+300 ₽', body)
        self.assertNotIn('900 ₽', body)
        self.assertRegex(buttons, r'^<tg-button[^>]*data="pay_options:1"')
        self.assertIn('data="tariff:5">👑 ВСЁ СРАЗУ · +300 ₽</tg-button>', buttons)
        self.assertLess(buttons.index('data="preview:1"'), buttons.index('data="tariff:5"'))

        await self.click(303, 'preview:1')
        preview_card = self.session.for_method('sendRichMessage')[-1].rich_message.html
        self.assertIn('data="tariff:5">👑 ВСЁ СРАЗУ · +300 ₽</tg-button>', preview_card)

        await self.db.execute("UPDATE tariffs SET rub=750,stars=375,channel_ids='-100999' WHERE id=2")
        await self.click(202, 'tariff:2')
        cheaper_card = self.session.for_method('sendRichMessage')[-1].rich_message.html
        _, cheaper_btns = cheaper_card.split('<tg-button-row>', 1)
        self.assertIn('data="tariff:5">🔥 ВСЁ СРАЗУ за 710 ₽ (выгоднее)</tg-button>', cheaper_btns)
        self.assertNotIn('−40 ₽', cheaper_btns)
        self.assertLess(cheaper_btns.index('data="tariff:5"'), cheaper_btns.index('data="preview:2"'))

        await self.db.execute("INSERT INTO promos(code,discount,discount_percent,max_uses,enabled) "
                              "VALUES('BUNDLE20',0,20,1,1)")
        await self.shop.activate_promo(303, 'BUNDLE20')
        await self.click(303, 'tariff:1')
        discounted_card = self.session.for_method('sendRichMessage')[-1].rich_message.html
        body, buttons = discounted_card.split('<tg-button-row>', 1)
        self.assertIn('480 ₽', body)
        self.assertNotIn('720 ₽', body)
        self.assertNotIn('+240 ₽', body)
        self.assertIn('data="tariff:5">👑 ВСЁ СРАЗУ · +240 ₽</tg-button>', buttons)

        self.session.rich_supported = False
        await self.click(303, 'tariff:1')
        fallback = self.session.for_method('sendMessage')[-1]
        self.assertNotIn('+240 ₽', fallback.text)
        self.assertEqual(fallback.reply_markup.inline_keyboard[1][0].callback_data, 'preview:1')
        self.assertEqual(fallback.reply_markup.inline_keyboard[2][0].text, '👑 ВСЁ СРАЗУ · +240 ₽')

    async def test_pending_card_invoice_has_a_blue_button(self):
        self.start_dispatcher()
        await self.db.register(202)
        order = await self.shop.create_order(202, 1, '2328')
        url = 'https://example.com/card-invoice'
        await self.db.execute('UPDATE orders SET payment_url=? WHERE id=?', (url, order['id']))
        with patch.object(self.payments, 'reconcile', new=AsyncMock()):
            await self.click(202, f"check:{order['id']}")
        markup = self.session.for_method('sendMessage')[-1].reply_markup
        [[check_button], [invoice_button]] = markup.inline_keyboard
        self.assertEqual(check_button.callback_data, f"check:{order['id']}")
        self.assertEqual((invoice_button.url, invoice_button.style), (url, 'primary'))

    async def test_native_post_transport_preserves_actions_media_and_protection(self):
        self.bot.default = DefaultBotProperties(parse_mode='HTML', protect_content=True)
        self.session.middleware(embed_post_buttons)
        self.session.rich_supported = True
        markup = kb((cb('Тариф <A>', 'tariff:1', style='primary'),),
                    (link('Открыть', 'https://example.com/?a=1&b=2'),
                     InlineKeyboardButton(text='Копировать', copy_text=CopyTextButton(text='a&b'))))
        await self.bot.send_photo(202, BufferedInputFile(b'file', 'test.jpg'), caption='<b>Фото</b>', reply_markup=markup)
        rich = self.session.for_method('sendRichMessage')[-1]
        self.assertTrue(rich.rich_message.html.startswith('<img '))
        self.assertIn('<b>Фото</b>', rich.rich_message.html)
        self.assertIn('data="tariff:1" style="primary">Тариф &lt;A&gt;', rich.rich_message.html)
        self.assertIn('url="https://example.com/?a=1&amp;b=2"', rich.rich_message.html)
        self.assertIn('type="copy_text" text="a&amp;b"', rich.rich_message.html)
        self.assertIsNone(rich.reply_markup)
        files = {}
        form = self.session.prepare_value(rich.rich_message, self.bot, files)
        self.assertIn('attach://', form)
        self.assertEqual(len(files), 1)
        self.assertEqual(self.session.prepare_value(rich.protect_content, self.bot, {}), 'true')

        await self.bot.edit_message_text('Готово', chat_id=202, message_id=42, reply_markup=markup)
        edit = self.session.for_method('editMessageText')[-1]
        self.assertIn('data="tariff:1"', edit.rich_message.html)
        self.assertIsNone(edit.reply_markup)

        self.session.rich_supported = False
        await self.bot.send_message(202, 'Готово', reply_markup=markup)
        self.assertEqual(self.session.for_method('sendMessage')[-1].reply_markup, markup)

    async def test_public_stats_keeps_demo_feed_and_includes_real_sales(self):
        self.start_dispatcher()
        await self.db.set_setting(LAYOUT_SETTING, POST_LAYOUT)
        self.session.rich_supported = True
        await self.feed(message=self.message(401, text='/start'))
        home = self.session.for_method('sendRichMessage')[-1].rich_message.html
        self.assertIn('data="catalog" style="primary">📱 Посмотреть архивы', home)
        self.assertIn('data="info" style="link"', home)
        self.assertIn('data="stats" style="link"', home)
        await self.db.execute("INSERT INTO simulated_sales(title,timestamp) VALUES('Несуществующая покупка',?)",
                              (int(time()),))
        await self.db.set_setting('project_started_at', in_seconds(-90 * 86400 - 60))

        await self.click(401, 'stats')
        report = self.session.for_method('sendRichMessage')[-1].rich_message.html
        self.assertNotIn('Демо', report)
        self.assertNotIn('🧪', report)
        self.assertEqual(report.count('✅ '), 5)
        self.assertIn('Лента покупок', report)
        self.assertIn('Проект работает</td><td><b>90 дн.', report)
        bundle = await self.shop.get_tariff(5)
        self.assertIn(f"Популярный раздел</td><td><b>{bundle['title']}</b>", report)
        self.assertNotIn('Несуществующая покупка', report)

        order = await self.shop.create_order(401, 1, 'stars')
        await self.shop.settle_stars(order['id'], 401, order['amount_stars'], 'stats-purchase')
        await self.db.execute("UPDATE orders SET title='Реальный заказ' WHERE id=?", (order['id'],))
        await self.click(401, 'refresh_stats')
        report = self.session.for_method('sendRichMessage')[-1].rich_message.html
        self.assertNotIn('Демо', report)
        self.assertNotIn('🧪', report)
        self.assertEqual(report.count('✅ '), 5)
        self.assertIn('✅ Реальный заказ', report)
        self.assertNotIn('Оплачено за 30 дней', report)
        self.assertNotIn('Подтверждённые покупки', report)

        await self.click(401, 'tariff:1')
        card = self.session.for_method('sendRichMessage')[-1].rich_message.html
        self.assertNotIn('Покупатели', card)
        self.assertIn('Вы уже приобрели этот товар', card)

        await self.shop.refund_stars('stats-purchase', order['amount_stars'], user_id=401)
        self.session.rich_supported = False
        await self.click(401, 'refresh_stats')
        report = self.session.for_method('sendMessage')[-1].text
        self.assertNotIn('Демо', report)
        self.assertNotIn('🧪', report)
        self.assertEqual(report.count('✅ '), 5)
        self.assertNotIn('Реальный заказ', report)
        self.assertNotIn('Подтверждённые покупки', report)
        self.assertNotIn('Оплачено за 30 дней', report)

    async def test_acquisition_and_payment_reports_use_real_starts_and_payment_history(self):
        self.start_dispatcher()
        self.assertEqual(await payment_breakdown(self.db, 7), [])
        await self.db.register(401)
        old = await self.shop.create_order(401, 1, 'stars')
        sixty_days_ago = datetime.now(timezone.utc) - timedelta(days=60)
        await self.shop.settle_stars(old['id'], 401, old['amount_stars'], 'old-payment', paid_at=sixty_days_ago)
        await self.shop.refund_stars('old-payment', old['amount_stars'], user_id=401)

        for uid in (401, 402, 403):
            await self.join(uid, -100901)
        for uid in (401, 402):
            await self.feed(message=self.message(uid, text='/start'))
            await self.click(uid, 'pay_options:1')
            invoice = self.session.for_method('createInvoiceLink')[-1]
            await self.shop.settle_stars(invoice.payload, uid, invoice.prices[0].amount, f'new-{uid}')
        await self.click(403, 'catalog')
        await self.db.register(404)
        gift = await self.shop.create_order(404, 1, 'admin')
        await self.shop.settle(gift['id'], 'admin')

        report = await acquisition_summary(self.db, 7, -100901)
        self.assertEqual(report, {'requests': 3, 'applicants': 3, 'delivered': 0, 'started': 2,
                                  'issued': 2, 'buyers': 2, 'first_buyers': 1,
                                  'repeat_buyers': 1, 'repeat_payments': 1})
        by_stage = {row['stage']: row for row in await payment_breakdown(self.db, 7)}
        expected = {'payments': 1, 'buyers': 1, 'stars': old['amount_stars'], 'rub': 0}
        self.assertEqual(by_stage['first'], {'stage': 'first', **expected})
        self.assertEqual(by_stage['repeat'], {'stage': 'repeat', **expected})
        await self.click(99, 'adm:payreport:7')
        self.assertIn('Повторные оплаты', self.session.for_method('sendMessage')[-1].text)
        await self.click(99, 'adm:funnel:7:-100901')
        self.assertIn('Нажали /start · <b>2', self.session.for_method('sendMessage')[-1].text)

    async def test_stars_payment_screen_is_eligible_for_cart_without_pre_checkout(self):
        from aurora_bot.alerts import dispatch_abandoned_cart_reminders, dispatch_tariff_view_reminders

        self.start_dispatcher()
        await self.click(202, 'tariff:1')
        aged = in_seconds(-25 * 60)
        await self.db.execute('UPDATE users SET last_viewed_at=? WHERE user_id=202', (aged,))
        await self.click(202, 'pay_options:1')
        user = await self.shop.profile(202)
        self.assertGreater(user['last_viewed_at'], aged)
        order = await self.db.read("SELECT * FROM orders WHERE user_id=202 AND provider='stars'")
        self.assertEqual(order['checkout_id'], '')
        self.assertTrue(order['payment_url'])
        self.assertTrue(order['checkout_shown_at'])
        self.assertEqual(await dispatch_tariff_view_reminders(self.bot, self.db, self.shop), 0)

        await self.db.execute('UPDATE users SET last_viewed_at=? WHERE user_id=202', (aged,))
        self.assertEqual(await dispatch_abandoned_cart_reminders(self.bot, self.db, self.shop), 0)
        await self.db.execute('UPDATE orders SET checkout_shown_at=? WHERE id=?', (aged, order['id']))
        self.assertEqual(await dispatch_tariff_view_reminders(self.bot, self.db, self.shop), 0)
        self.assertEqual(await dispatch_abandoned_cart_reminders(self.bot, self.db, self.shop), 1)
        self.assertEqual(await dispatch_abandoned_cart_reminders(self.bot, self.db, self.shop), 0)
        self.assertEqual(await dispatch_tariff_view_reminders(self.bot, self.db, self.shop), 0)
        touch = await self.db.read('SELECT campaign FROM campaign_touches WHERE user_id=202 AND sent_at IS NOT NULL')
        self.assertEqual(touch['campaign'], 'cart')

    async def test_one_tap_discount_and_upgrade_paths_across_funnel(self):
        from aurora_bot.alerts import dispatch_abandoned_cart_reminders, dispatch_tariff_view_reminders
        from aurora_bot.pushes import prepare_promo_push

        self.start_dispatcher()
        await self.db.set_setting('promo_push_mode', 'personal')
        await self.db.execute("UPDATE tariffs SET channel_ids='-100555' WHERE id=5")
        await self.db.register(202, 'buyer', 'Buyer', via_start=True)
        await self.db.execute(
            "INSERT INTO promos(code, discount, discount_percent, max_uses, enabled, owner_user_id, is_personal) "
            "VALUES('PASS_TEST20', 0, 20, 1, 1, 202, 1)"
        )
        await self.db.execute(
            "UPDATE users SET promo_push_code='PASS_TEST20', last_viewed_tariff_id=1, last_viewed_at=? WHERE user_id=202",
            (in_seconds(-15 * 60),),
        )

        # 1) View reminder + promo push offer 1-tap discounted tariff jump with campaign tracking
        user_202 = await self.shop.profile(202)
        _, push_kb, _, _ = await prepare_promo_push(self.db, user_202)
        push_cbs = [b.callback_data for row in push_kb.inline_keyboard for b in row]
        self.assertIn('claim_promo:PASS_TEST20', push_cbs)
        self.assertIn('claim_tariff:1:PASS_TEST20', push_cbs)

        await dispatch_tariff_view_reminders(self.bot, self.db, self.shop)
        view_msg = self.session.for_method('sendMessage')[-1]
        self.assertIn('claim_pay:1:PASS_TEST20', str(view_msg.reply_markup))

        # 2) Catalog, tariff card, and checkout surface 1-tap promo recovery while unapplied
        await self.click(202, 'catalog')
        self.assertIn('claim_promo:PASS_TEST20', str(self.session.for_method('sendMessage')[-1].reply_markup))
        await self.click(202, 'tariff:1')
        self.assertIn('claim_tariff:1:PASS_TEST20', str(self.session.for_method('sendMessage')[-1].reply_markup))
        await self.click(202, 'pay_options:1')
        checkout_markup = str(self.session.for_method('sendMessage')[-1].reply_markup)
        self.assertIn('claim_pay:1:PASS_TEST20', checkout_markup)

        # 3) Abandoned cart reminder prioritizes 1-tap promo checkout without competing full-price CTA
        await self.db.execute('UPDATE orders SET created_at=?,invoice_sent_at=? WHERE user_id=202',
                              (in_seconds(-20 * 60), in_seconds(-20 * 60)))
        self.assertEqual(await dispatch_abandoned_cart_reminders(self.bot, self.db, self.shop), 0)
        order = await self.db.read("SELECT * FROM orders WHERE user_id=202 AND provider='stars' AND status='pending'")
        self.assertTrue(await self.shop.authorize_stars(order['id'], 202, order['amount_stars'], 'cart-intent'))
        self.assertEqual(await dispatch_abandoned_cart_reminders(self.bot, self.db, self.shop), 0)
        await self.db.execute('UPDATE orders SET checkout_until=? WHERE id=?', (in_seconds(-60), order['id']))
        self.assertEqual(await dispatch_abandoned_cart_reminders(self.bot, self.db, self.shop), 0)
        await self.db.execute("UPDATE campaign_touches SET sent_at=? WHERE user_id=202 AND campaign='view'",
                              (in_seconds(-121 * 60),))
        self.assertEqual(await dispatch_abandoned_cart_reminders(self.bot, self.db, self.shop), 1)
        cart_markup = self.session.for_method('sendMessage')[-1].reply_markup
        cart_cbs = [b.callback_data for row in cart_markup.inline_keyboard for b in row if b.callback_data]
        self.assertFalse(any(':pay_options:1' in c for c in cart_cbs))
        tracked_claim_pay = next(c for c in cart_cbs if ':claim_pay:1:PASS_TEST20' in c)

        # Abandoned cart WITHOUT quick promo includes direct checkout CTA (:pay_options:1)
        await self.db.register(404, 'plain', 'Plain', via_start=True)
        plain_order = await self.shop.create_order(404, 1, 'stars')
        await self.shop.mark_invoice_sent(plain_order['id'], 'https://t.me/test_invoice')
        self.assertTrue(await self.shop.authorize_stars(plain_order['id'], 404, plain_order['amount_stars'], 'plain-cart'))
        await self.db.execute('UPDATE orders SET checkout_until=? WHERE id=?', (in_seconds(-60), plain_order['id']))
        await dispatch_abandoned_cart_reminders(self.bot, self.db, self.shop)
        plain_cart_cbs = [
            b.callback_data
            for row in self.session.for_method('sendMessage')[-1].reply_markup.inline_keyboard
            for b in row if b.callback_data
        ]
        self.assertTrue(any(':pay_options:1' in c for c in plain_cart_cbs))

        # 4) Tapping tracked claim_pay activates promo and immediately renders discounted checkout (79 Stars / 152 RUB)
        await self.click(202, tracked_claim_pay)
        discounted_checkout = self.session.for_method('sendMessage')[-1]
        self.assertIn('PASS_TEST20', discounted_checkout.text)
        self.assertIn('79 Stars', discounted_checkout.text)
        self.assertEqual((await self.shop.profile(202))['active_promo'], 'PASS_TEST20')
        latest_order = await self.db.read(
            "SELECT amount_rub, amount_stars, promo_code FROM orders WHERE user_id=202 ORDER BY rowid DESC LIMIT 1"
        )
        self.assertEqual((latest_order['amount_rub'], latest_order['amount_stars'], latest_order['promo_code']),
                         (152, 79, 'PASS_TEST20'))

        # 4b) Pending check_payment returns retry + invoice link buttons instead of a dead end
        pending_ext = await self.shop.create_order(404, 1, 'cryptopay')
        await self.db.execute(
            "UPDATE orders SET payment_url='https://t.me/CryptoBot?start=inv-pending' WHERE id=?",
            (pending_ext['id'],),
        )
        with patch.object(self.payments, 'reconcile', AsyncMock(return_value=None)):
            await self.click(404, f"check:{pending_ext['id']}")
        pending_msg = self.session.for_method('sendMessage')[-1]
        pending_btns = [b for row in pending_msg.reply_markup.inline_keyboard for b in row]
        self.assertIn(f"check:{pending_ext['id']}", [b.callback_data for b in pending_btns])
        self.assertIn('https://t.me/CryptoBot?start=inv-pending', [b.url for b in pending_btns])

        # 5) The catalog upgrade shortcut opens the product card before checkout.
        paid_order = await self.shop.create_order(202, 1, 'stars')
        await self.shop.settle_stars(paid_order['id'], 202, paid_order['amount_stars'], 'chg-conv-1')
        await self.click(202, 'catalog')
        catalog_markup = self.session.for_method('sendMessage')[-1].reply_markup
        upgrade_button = next(button for row in catalog_markup.inline_keyboard for button in row
                              if button.text.startswith('⚡ Апгрейд до '))
        self.assertEqual(upgrade_button.callback_data, 'tariff:5')
        self.assertNotIn('₽', upgrade_button.text)
        await self.click(202, upgrade_button.callback_data)
        self.assertIn('up_pay_options:5', str(self.session.for_method('sendMessage')[-1].reply_markup))

        # 6) Second user claiming straight on tariff card via claim_tariff refreshes card with reduced price
        await self.db.register(303, 'viewer', 'Viewer', via_start=True)
        await self.db.execute("UPDATE promos SET enabled=1 WHERE code='LUXURYNEW'")
        await self.click(303, 'claim_tariff:1:LUXURYNEW')
        card_after_claim = self.session.for_method('sendMessage')[-1]
        self.assertIn('LUXURYNEW', card_after_claim.text)
        self.assertIn('40 ₽', card_after_claim.text)
        buttons_by_callback = {
            button.callback_data: button.text
            for row in card_after_claim.reply_markup.inline_keyboard for button in row
        }
        self.assertEqual(buttons_by_callback['pay_options:1'], '💳 Получить доступ')
        self.assertEqual(buttons_by_callback['tariff:5'], '👑 ВСЁ СРАЗУ · +800 ₽')
        self.assertNotIn('+800 ₽', card_after_claim.text)

        # 7) Personal promo expiry reminder fires once inside the final 60 minutes under promo_exp campaign
        from aurora_bot.pushes import dispatch_promo_expiry_reminders

        await self.db.set_setting('promo_push_enabled', '1')
        await self.db.register(505, 'urgent', 'Urgent', via_start=True)
        await self.db.execute(
            "INSERT INTO promos(code, discount, discount_percent, max_uses, enabled, owner_user_id, is_personal, expires_at) "
            "VALUES('EXP505', 0, 20, 1, 1, 505, 1, ?)",
            (in_seconds(30 * 60),),
        )
        await self.db.execute(
            "UPDATE users SET promo_push_sent=1, promo_push_code='EXP505', promo_push_sent_at=?, "
            "last_viewed_tariff_id=1 WHERE user_id=505",
            (in_seconds(-2 * 3600),),
        )
        self.assertEqual(await dispatch_promo_expiry_reminders(self.bot, self.db, self.shop), 1)
        self.assertEqual(await dispatch_promo_expiry_reminders(self.bot, self.db, self.shop), 0)
        exp_msg = self.session.for_method('sendMessage')[-1]
        self.assertIn('20%', exp_msg.text)
        exp_cbs = [b.callback_data or '' for row in exp_msg.reply_markup.inline_keyboard for b in row]
        self.assertTrue(any('claim_pay:1:EXP505' in c for c in exp_cbs))
        self.assertTrue(any('claim_promo:EXP505' in c for c in exp_cbs))
        exp_touch = await self.db.read("SELECT campaign, sent_at FROM campaign_touches WHERE user_id=505")
        self.assertEqual(exp_touch['campaign'], 'promo_exp')
        self.assertIsNotNone(exp_touch['sent_at'])

        # 7b) Cold /start lead who opened zero cards gets 5m express nudge under cold_nudge campaign
        from aurora_bot.alerts import dispatch_cold_start_nudges

        await self.db.register(606, 'silent', 'SilentLead', via_start=True)
        await self.db.execute("UPDATE users SET first_start_at=? WHERE user_id=606", (in_seconds(-25 * 60),))
        self.assertEqual(await dispatch_cold_start_nudges(self.bot, self.db, self.shop), 1)
        self.assertEqual(await dispatch_cold_start_nudges(self.bot, self.db, self.shop), 0)
        nudge_cbs = [
            b.callback_data or ''
            for row in self.session.for_method('sendMessage')[-1].reply_markup.inline_keyboard
            for b in row
        ]
        self.assertTrue(any(c.endswith(':tariff:1') for c in nudge_cbs))
        nudge_touch = await self.db.read("SELECT campaign, sent_at FROM campaign_touches WHERE user_id=606")
        self.assertEqual(nudge_touch['campaign'], 'cold_nudge')
        self.assertIsNotNone(nudge_touch['sent_at'])

        # 7c) 24h second-wave winback fires once after initial personal promo expires, minting deeper LAST_ discount
        from aurora_bot.pushes import dispatch_winback_pushes

        await self.db.set_setting('promo_push_discount', '25%')
        await self.db.register(707, 'cold24', 'Cold24', via_start=True)
        await self.db.execute(
            "INSERT INTO promos(code, discount, discount_percent, max_uses, enabled, owner_user_id, is_personal, expires_at) "
            "VALUES('OLD707', 0, 25, 1, 1, 707, 1, ?)",
            (in_seconds(-20 * 3600),),
        )
        await self.db.execute(
            "UPDATE users SET promo_push_sent=1, promo_push_code='OLD707', promo_push_sent_at=?, "
            "last_viewed_tariff_id=5 WHERE user_id=707",
            (in_seconds(-30 * 3600),),
        )
        self.assertEqual(await dispatch_winback_pushes(self.bot, self.db, self.shop), 1)
        self.assertEqual(await dispatch_winback_pushes(self.bot, self.db, self.shop), 0)
        wb_msg = self.session.for_method('sendMessage')[-1]
        self.assertIn('30%', wb_msg.text)
        wb_user = await self.shop.profile(707)
        wb_code = wb_user['promo_push_code']
        self.assertTrue(wb_code.startswith('WIN_'))
        wb_cbs = [b.callback_data or '' for row in wb_msg.reply_markup.inline_keyboard for b in row]
        tracked_wb_entry = next(c for c in wb_cbs if f':claim_pay:1:{wb_code}' in c)
        self.assertTrue(any(f':claim_pay:5:{wb_code}' in c for c in wb_cbs))
        wb_touch = await self.db.read("SELECT campaign, sent_at FROM campaign_touches WHERE user_id=707")
        self.assertEqual(wb_touch['campaign'], 'winback')
        self.assertIsNotNone(wb_touch['sent_at'])

        # Clicking the winback 1-tap button immediately opens 30%-discounted checkout (133 RUB / 69 Stars)
        await self.click(707, tracked_wb_entry)
        wb_order = await self.db.read(
            "SELECT amount_rub, amount_stars, promo_code FROM orders WHERE user_id=707 ORDER BY rowid DESC LIMIT 1"
        )
        self.assertEqual((wb_order['amount_rub'], wb_order['amount_stars'], wb_order['promo_code']),
                         (133, 69, wb_code))

        # 8) Deactivated tariff on claim_tariff reports unavailable without raising double callback answer
        await self.db.execute("UPDATE tariffs SET active=0 WHERE id=1")
        ans_before = len(self.session.for_method('answerCallbackQuery'))
        await self.click(303, 'claim_tariff:1:LUXURYNEW')
        self.assertEqual(len(self.session.for_method('answerCallbackQuery')), ans_before + 1)
        self.assertIn('временно недоступен', self.session.for_method('sendMessage')[-1].text)

    async def test_project_rename_refreshes_existing_menu_and_brand_templates(self):
        self.start_dispatcher()
        await self.db.set_setting('project_name', 'Old & Club')
        await self.db.set_setting('catalog', '<a href="https://t.me/LuxuryHub">Old &amp; Club</a> · {name}')
        await self.db.set_setting('join_welcome', '<b>Old &amp; Club</b> · {name}')
        await self.db.set_setting('promo_push_text', 'LuxuryHub · код {code}')
        await self.db.set_setting('promo_push_mode', 'personal')
        await self.db.set_setting('reviews_visible', '1')
        await self.db.execute("""INSERT INTO reviews(media_id,media_type,caption,created_at)
            VALUES('feedback','photo','Old &amp; Club · @LuxuryHub',?)""", (in_seconds(-1),))
        old_push_settings = await push_settings(self.db)
        await self.feed(message=self.message(202, text='/start'))
        self.assertIn('Old &amp; Club', self.session.for_method('sendMessage')[-1].text)

        await self.click(99, 'adm:setting:project_name')
        await self.feed(message=self.message(99, text='New <Club>'))
        self.assertEqual(await self.db.project_name(), 'New <Club>')
        await self.feed(message=self.message(202, text=MENU_HELP))
        self.assertIn('New &lt;Club&gt;', self.session.for_method('sendMessage')[-1].text)

        count = len(self.session.for_method('sendMessage'))
        await self.feed(message=self.message(202, text=MENU_PROFILE))
        self.assertEqual(len(self.session.for_method('sendMessage')), count + 1)
        self.assertIn('New &lt;Club&gt;', self.session.for_method('sendMessage')[-1].text)
        await self.feed(message=self.message(202, text='/terms'))
        self.assertIn('New &lt;Club&gt;', self.session.for_method('sendMessage')[-1].text)
        await self.click(202, 'catalog')
        self.assertIn('<a href="https://t.me/LuxuryHub">New &lt;Club&gt;</a>', self.session.for_method('sendMessage')[-1].text)

        user = await self.shop.profile(202)
        self.assertEqual(await send_promo_push_to_user(self.bot, self.db, user, old_push_settings), 'sent')
        self.assertIn('New &lt;Club&gt;', self.session.for_method('sendMessage')[-1].text)
        review = await self.db.read("SELECT * FROM reviews WHERE media_id='feedback'")
        await self.db.execute("UPDATE campaign_touches SET sent_at=? WHERE user_id=202 AND campaign='promo'",
                              (in_seconds(-121 * 60),))
        self.assertEqual(await send_review_push_to_user(
            self.bot, self.db, self.shop, user, old_push_settings, review=review,
        ), 'sent')
        self.assertEqual(self.session.for_method('sendPhoto')[-1].caption, 'New &lt;Club&gt; · @LuxuryHub')

        await self.click(99, 'adm:setting:project_name')
        await self.feed(message=self.message(99, text='Final Club'))
        await self.click(202, 'catalog')
        catalog = self.session.for_method('sendMessage')[-1]
        self.assertIn('<a href="https://t.me/LuxuryHub">Final Club</a>', catalog.text)

    async def test_dispatcher_stars_and_access_lifecycle(self):
        self.start_dispatcher()
        try:
            await self.membership(-100900, administrator=True)
            known = await self.db.read('SELECT * FROM welcome_channels WHERE chat_id=-100900')
            self.assertEqual((known['is_admin'], known['can_invite'], known['enabled']), (1, 1, 0))
            await self.join(202, -100900)
            self.assertEqual(self.session.for_method('sendPhoto'), [])

            await self.click(99, 'adm:greetswitch:main:1')
            panel = self.session.for_method('sendMessage')[-1].reply_markup
            self.assertEqual(panel.inline_keyboard[0][0].style, 'danger')
            await self.click(99, 'adm:greetset:-100900:enabled:1')
            await self.join(205, -1001)
            self.assertEqual(self.session.for_method('sendPhoto')[-1].chat_id, 205)
            self.assertEqual(self.session.for_method('declineChatJoinRequest')[-1].user_id, 205)
            await self.join(202, -100900)
            self.assertEqual(len(self.session.for_method('sendPhoto')), 2)
            photo = self.session.for_method('sendPhoto')[-1]
            start = photo.reply_markup.inline_keyboard[0][0].url.split('start=')[1]
            self.assertRegex(start, r'^g_[a-f0-9]{32}$')
            self.assertEqual(photo.reply_markup.inline_keyboard[0][0].text, '🔞 Открыть фулл →')
            self.assertEqual(photo.reply_markup.inline_keyboard[0][0].style, 'success')
            self.assertIn('оригинал со звуком уже в резерве', photo.caption)
            self.assertIn('Tester', photo.caption)
            self.assertNotIn('Доступные тарифы', photo.caption)
            self.assertEqual(self.session.for_method('approveChatJoinRequest'), [])
            await self.join(202, -100900)
            self.assertEqual(len(self.session.for_method('sendPhoto')), 2)

            await self.click(99, 'adm:greetset:-100900:auto_approve:1')
            await self.join(210, -100900)
            self.assertEqual(self.session.for_method('approveChatJoinRequest')[-1].user_id, 210)
            await self.click(99, 'adm:greetset:-100900:enabled:0')
            await self.click(99, 'adm:greetswitch:auto:1')
            await self.join(211, -100900)
            self.assertEqual(len(self.session.for_method('sendPhoto')), 3)
            await self.join(212, -100901)
            self.assertEqual(len(self.session.for_method('sendPhoto')), 4)
            self.assertEqual(self.session.for_method('approveChatJoinRequest')[-1].user_id, 210)
            await self.membership(-100901, administrator=False)
            await self.join(213, -100901)
            self.assertEqual(len(self.session.for_method('sendPhoto')), 4)
            await self.click(99, 'adm:greetswitch:main:0')
            await self.join(214, -100902)
            self.assertEqual(len(self.session.for_method('sendPhoto')), 4)

            await self.feed(message=self.message(99, chat={'id': -300, 'type': 'group'}, text='/admin'))
            self.assertFalse(any(call.chat_id == -300 for call in self.session.for_method('sendMessage')))
            await self.db.set_setting('sbp_details', 'legacy details')
            self.assertIsNone(await self.db.read('SELECT * FROM users WHERE user_id=202'))
            await self.feed(message=self.message(202, text=f'/start {start}'))
            self.assertIsNotNone(await self.db.read('SELECT * FROM users WHERE user_id=202'))
            opened_catalog = self.session.for_method('sendMessage')[-1].reply_markup
            self.assertIn('tariff:1', [button.callback_data for row in opened_catalog.inline_keyboard for button in row])
            await self.feed(message=self.message(202, text=MENU_CATALOG))
            catalog = self.session.for_method('sendMessage')[-1].reply_markup
            buttons = [row[0] for row in catalog.inline_keyboard]
            self.assertIn('tariff:1', [b.callback_data for b in buttons])
            self.assertEqual([button.style for button in buttons if button.callback_data.startswith('tariff:')],
                             ['primary', None, None, None, None])
            self.assertNotIn('home', [button.callback_data for button in buttons])
            await self.click(202, 'tariff:1')
            old_card = self.session.for_method('sendMessage')[-1].text
            self.assertIn('<b>на 30 дн.</b>', old_card)
            self.assertNotIn('Покупатели', old_card)
            await self.click(202, 'pay_options:1')
            await self.click(202, 'pay_options:1')
            self.assertEqual(len(self.session.for_method('sendInvoice')), 0)
            self.assertEqual(len(self.session.for_method('createInvoiceLink')), 1)
            invoice = self.session.for_method('createInvoiceLink')[-1]
            checkout_msg = self.session.for_method('sendMessage')[-1]
            checkout = checkout_msg.reply_markup
            self.assertNotIn('Условия покупки', checkout_msg.text)
            self.assertNotIn('Условия покупки', str(checkout))
            self.assertNotIn('terms:', str(checkout))
            self.assertNotIn('pay:manual', str(checkout))
            self.assertEqual(checkout.inline_keyboard[0][0].url, f'https://t.me/$invoice-{invoice.payload}')
            self.assertEqual(checkout.inline_keyboard[0][0].style, 'success')
            await self.click(202, 'ext_pay:2328:1')
            self.assertTrue(self.session.for_method('answerCallbackQuery')[-1].show_alert)
            self.assertIsNone(await self.db.read("SELECT 1 FROM orders WHERE provider='2328'"))
            amount = invoice.prices[0].amount
            await self.feed(pre_checkout_query={'id': 'query', 'from': self.user(202), 'currency': 'XTR',
                                               'total_amount': amount, 'invoice_payload': invoice.payload})
            self.assertTrue(self.session.for_method('answerPreCheckoutQuery')[-1].ok)

            # The successful-payment update is deliberately missing. Restart using the same database.
            await self.db.init()
            self.shop = Shop(self.db)
            self.access = AccessManager(self.db, self.shop)
            self.dp['shop'], self.dp['access'] = self.shop, self.access
            payer = {'type': 'user', 'transaction_type': 'invoice_payment',
                     'user': self.user(202), 'invoice_payload': invoice.payload}
            self.session.ledger = StarTransactions.model_validate({'transactions': [
                {'id': 'charge', 'amount': amount, 'date': 1794220000, 'source': payer}
            ]})
            await reconcile_stars(self.bot, self.db, self.shop)
            await reconcile_stars(self.bot, self.db, self.shop)
            await maintain_access(self.bot, self.db, self.access)
            self.assertEqual(len(await self.shop.purchases(202)), 1)
            self.assertEqual(await self.shop.tariff_buyers_count(1), 1)
            await self.click(202, 'tariff:1')
            self.assertNotIn('Покупатели', self.session.for_method('sendMessage')[-1].text)
            self.assertEqual(await funnel_summary(self.db, 7, -100900), {
                'requested': 3, 'delivered': 2, 'engaged': 1, 'bought': 1, 'engaged_bought': 1,
            })
            self.assertEqual(len(self.session.for_method('createChatInviteLink')), 4)
            grant = await self.db.read('SELECT * FROM grants WHERE chat_id=-1001')
            await self.join(203, -1001, grant['invite_url'])
            await self.join(202, -1001, grant['invite_url'])
            self.assertEqual(self.session.for_method('declineChatJoinRequest')[-1].user_id, 203)
            self.assertEqual(self.session.for_method('approveChatJoinRequest')[-1].user_id, 202)

            await self.click(99, f'adm:refundok:{invoice.payload}')
            self.assertEqual(len(self.session.for_method('refundStarPayment')), 1)
            await self.click(99, f'adm:refundok:{invoice.payload}')
            self.assertEqual(len(self.session.for_method('refundStarPayment')), 1)
            await maintain_access(self.bot, self.db, self.access)
            self.assertEqual((await self.shop.order(invoice.payload))['status'], 'refunded')
            self.assertEqual(await self.shop.tariff_buyers_count(1), 0)
            await self.click(202, 'tariff:1')
            self.assertNotIn('Покупатели', self.session.for_method('sendMessage')[-1].text)
            self.assertEqual(len(self.session.for_method('banChatMember')), 4)
            self.assertEqual((await funnel_summary(self.db, 7, -100900))['bought'], 0)

            # Create and publish a link-only product through the real admin wizard.
            await self.click(99, 'adm:newt')
            invite = 'https://t.me/+TestPrivateInvite'
            for value in ('Private link', 'Access by Telegram invitation', '250', '500', '0'):
                await self.feed(message=self.message(99, text=value))
            await self.feed(message=self.message(99, text='https://example.com/not-telegram'))
            self.assertIsNone(await self.db.read("SELECT * FROM tariffs WHERE title='Private link'"))
            await self.feed(message=self.message(99, text=invite))
            item = await self.db.read("SELECT * FROM tariffs WHERE title='Private link'")
            self.assertEqual(item['active'], 0)
            tid = item['id']
            await self.click(99, f'adm:tset:{tid}:1')
            self.assertEqual((await self.shop.get_tariff(tid))['active'], 0)
            self.assertIn('Загрузите фото', self.session.for_method('sendMessage')[-1].text)
            await self.click(99, f'adm:tf:{tid}:preview_description')
            await self.feed(message=self.message(99, text='Inside <the channel>'))
            await self.click(99, f'adm:tm:{tid}')
            await self.feed(message=self.message(99, photo=[
                {'file_id': 'product-photo', 'file_unique_id': 'product-unique', 'width': 1280, 'height': 720},
            ]))
            await self.click(99, f'adm:tpreview:{tid}:details')
            admin_preview = self.session.for_method('sendPhoto')[-1]
            self.assertEqual(admin_preview.photo, 'product-photo')
            self.assertIn('<blockquote>Inside &lt;the channel&gt;</blockquote>', admin_preview.caption)

            await self.click(99, f'adm:t:{tid}')
            inside_button = next(
                button for row in self.session.for_method('sendMessage')[-1].reply_markup.inline_keyboard
                for button in row if button.text == '👀 Что внутри?'
            )
            await self.click(99, inside_button.callback_data)
            inside = self.session.for_method('sendMessage')[-1]
            upload_button = inside.reply_markup.inline_keyboard[0][0]
            self.assertEqual(upload_button.text, '➕ Добавить медиа')
            await self.click(99, upload_button.callback_data)
            await self.feed(message=self.message(99, photo=[
                {'file_id': 'inside-photo', 'file_unique_id': 'inside-unique', 'width': 1280, 'height': 720},
            ]))
            inside = self.session.for_method('sendMessage')[-1]
            self.assertEqual(inside.reply_markup.inline_keyboard[0][0].text, '🎬 Заменить медиа')
            preview_button = inside.reply_markup.inline_keyboard[1][1]
            await self.click(99, preview_button.callback_data)
            self.assertEqual(self.session.for_method('sendPhoto')[-1].photo, 'inside-photo')

            await self.click(99, f'adm:tset:{tid}:1')
            await self.click(202, f'adm:tset:{tid}:0')
            self.assertEqual((await self.shop.get_tariff(tid))['active'], 1)
            await self.click(99, f'adm:tm:{tid}')
            await self.feed(message=self.message(99, text='удалить'))
            self.assertIn('сначала скройте товар', self.session.for_method('sendMessage')[-1].text)

            await self.feed(message=self.message(212, text='/start'))
            await self.click(212, f'tariff:{tid}')
            card = self.session.for_method('sendPhoto')[-1]
            self.assertEqual(card.photo, 'product-photo')
            self.assertIn('Access by Telegram invitation', card.caption)
            self.assertIn('<b>навсегда</b>', card.caption)
            self.assertIn('250 ⭐', card.caption)
            self.assertNotIn('Покупатели', card.caption)
            self.assertEqual(card.reply_markup.inline_keyboard[0][0].style, 'success')
            self.assertNotIn(invite, card.caption)

            await self.click(212, f'preview:{tid}')
            preview = self.session.for_method('sendPhoto')[-1]
            self.assertEqual(preview.photo, 'inside-photo')
            self.assertIn('<blockquote>Inside &lt;the channel&gt;</blockquote>', preview.caption)
            self.assertIn('250 ⭐', preview.caption)
            self.assertNotIn(invite, preview.caption)

            await self.click(212, f'pay_options:{tid}')
            self.assertEqual(len(self.session.for_method('sendInvoice')), 0)
            invoice = self.session.for_method('createInvoiceLink')[-1]
            amount = invoice.prices[0].amount
            self.assertNotIn(invite, str(invoice))
            await self.feed(pre_checkout_query={'id': 'link-query', 'from': self.user(212), 'currency': 'XTR',
                                               'total_amount': amount, 'invoice_payload': invoice.payload})
            self.assertTrue(self.session.for_method('answerPreCheckoutQuery')[-1].ok)
            await self.feed(message=self.message(212, successful_payment={
                'currency': 'XTR', 'total_amount': amount, 'invoice_payload': invoice.payload,
                'telegram_payment_charge_id': 'link-charge', 'provider_payment_charge_id': '',
            }, date=int(time())))
            await maintain_access(self.bot, self.db, self.access)
            delivery = self.session.for_method('sendMessage')[-1]
            self.assertEqual(delivery.chat_id, 212)
            self.assertEqual(delivery.reply_markup.inline_keyboard[0][0].url, invite)
            self.assertEqual(len(self.session.for_method('createChatInviteLink')), 4)
            await self.click(212, f'tariff:{tid}')
            self.assertNotIn('Покупатели', self.session.for_method('sendPhoto')[-1].caption)
            purchase = (await self.shop.purchases(212))[0]
            replacement = 'https://t.me/+NewPrivateInvite'
            await self.click(99, f"adm:fixlinks:{purchase['id']}")
            await self.feed(message=self.message(99, text=replacement))
            await maintain_access(self.bot, self.db, self.access)
            self.assertEqual(self.session.for_method('sendMessage')[-1].reply_markup.inline_keyboard[0][0].url,
                             replacement)
            self.assertEqual(await funnel_summary(self.db, 7, -100901), {
                'requested': 2, 'delivered': 1, 'engaged': 1, 'bought': 1, 'engaged_bought': 1,
            })
            sales = await product_sales(self.db, 7, 10, 0)
            self.assertEqual([(row['id'], row['sales'], row['stars']) for row in sales], [(tid, 1, 250)])
            await self.click(99, 'adm:funnel:7:-100901')
            self.assertIn('100,0%', self.session.for_method('sendMessage')[-1].text)

            await self.click(99, 'adm:lookuporder')
            await self.feed(message=self.message(99, text=invoice.payload[:8]))
            self.assertIn(invoice.payload, self.session.for_method('sendMessage')[-1].text)
            admin_panel = self.message(99, text='Admin panel', **{
                'from': {**self.user(123), 'is_bot': True},
                'reply_markup': {'inline_keyboard': [[{'text': 'Orders', 'callback_data': 'adm:orders'}]]},
            })
            await self.feed(callback_query={'id': 'nav', 'from': self.user(99), 'chat_instance': 'test',
                                            'message': admin_panel, 'data': 'adm:orders:paid:0'})
            self.assertIn('Оплачены', self.session.for_method('editMessageText')[-1].text)
            purchase = (await self.shop.purchases(212))[0]
            await self.click(99, f"adm:revoke:{purchase['id']}")
            self.assertIsNone((await self.shop.purchases(212))[0]['expires_at'])
            await self.click(99, f"adm:revokeok:{purchase['id']}")
            await self.click(212, 'accesses')
            self.assertNotIn(replacement, str(self.session.for_method('sendMessage')[-1].reply_markup))
        finally:
            await self.dp.fsm.close()

    async def test_2328_retries_when_merchant_lookup_fails(self):
        await self.db.register(202)
        order = await self.shop.create_order(202, 1, '2328')
        await self.shop.set_external(order['id'], '2328', 'invoice-id', 'https://shop.example/pay')
        event = {'order_id': order['id'], 'uuid': 'invoice-id', 'amount': str(order['amount_rub']),
                 'currency': 'RUB', 'payment_status': 'paid'}
        event['sign'] = self.payments.gateway.signature(event, self.config.key_2328)
        self.payments.gateway.info = AsyncMock(side_effect=TimeoutError)
        async with TestClient(TestServer(make_app(self.config, self.shop, self.payments))) as client:
            invalid = await client.post('/webhooks/2328', json={**event, 'sign': chr(233) * 64})
            self.assertEqual(invalid.status, 401)
            failed = await client.post('/webhooks/2328', json=event)
            self.assertEqual(failed.status, 503)
            self.assertEqual((await self.shop.order(order['id']))['status'], 'pending')
            self.payments.gateway.info = AsyncMock(return_value=event)
            for _ in range(2):
                response = await client.post('/webhooks/2328', json=event)
                self.assertEqual(response.status, 200)
            refund = {**event, 'payment_status': 'refund_paid'}
            refund.pop('sign')
            refund['sign'] = self.payments.gateway.signature(refund, self.config.key_2328)
            response = await client.post('/webhooks/2328', json=refund)
            self.assertEqual(response.status, 503)
            self.assertEqual((await self.shop.order(order['id']))['status'], 'paid')
            self.assertTrue((await self.shop.order(order['id']))['refund_requested_at'])
            self.payments.gateway.info = AsyncMock(return_value=refund)
            for payload in (refund, refund, event):
                response = await client.post('/webhooks/2328', json=payload)
                self.assertEqual(response.status, 200)
            self.assertEqual((await self.shop.order(order['id']))['status'], 'refunded')
        self.assertEqual(len(await self.shop.purchases(202)), 1)
        self.assertLessEqual((await self.shop.purchases(202))[0]['expires_at'], in_seconds(0))

    async def test_2328_polling_reconciles_refund_without_webhook(self):
        await self.db.register(202)
        order = await self.shop.create_order(202, 1, '2328')
        await self.shop.set_external(order['id'], '2328', 'invoice-id', 'https://shop.example/pay')
        await self.shop.settle(order['id'], '2328', external_id='invoice-id')
        self.payments.gateway.info = AsyncMock(return_value={'payment_status': 'refund_paid'})
        await reconcile_external(self.config, self.db, self.payments)
        self.assertEqual((await self.shop.order(order['id']))['status'], 'refunded')

    async def test_explicit_greeting_source_is_not_overwritten_by_plain_click(self):
        await self.db.register(202)
        for event_id, chat_id, age in (('a' * 32, -100900, -80), ('b' * 32, -100901, -10)):
            await self.db.execute("""INSERT INTO greeting_events(id,chat_id,user_id,requested_at,sent_at)
                VALUES(?,?,?,?,?)""", (event_id, chat_id, 202, int(time()) + age, in_seconds(age)))
        await record_engagement(self.db, 202, 'g_' + 'a' * 32)
        await record_engagement(self.db, 202)
        order = await self.shop.create_order(202, 1, 'stars')
        self.assertEqual(order['greeting_event_id'], 'a' * 32)

    async def test_external_polling_moves_past_failed_invoices(self):
        await self.db.register(202)
        ids = []
        for index in range(11):
            order = await self.shop.create_order(202, 1, '2328')
            await self.shop.set_external(order['id'], '2328', str(index + 1), 'https://shop.example/pay')
            await self.db.execute('UPDATE orders SET expires_at=?,created_at=? WHERE id=?',
                                  (in_seconds(-1), in_seconds(-100 + index), order['id']))
            ids.append(order['id'])
        self.payments.reconcile = AsyncMock(return_value=False)
        await reconcile_external(self.config, self.db, self.payments)
        self.assertEqual(self.payments.reconcile.await_count, 10)
        await reconcile_external(self.config, self.db, self.payments)
        self.assertEqual(self.payments.reconcile.await_args.args[0]['id'], ids[-1])
