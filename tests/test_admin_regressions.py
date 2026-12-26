from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
import sqlite3
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import SendMediaGroup, SendPhoto
from aiogram.types import Chat, MessageOriginChannel, Update

from aurora_bot import handlers_admin as admin
from aurora_bot import handlers_user as public
from aurora_bot.access import AccessManager
from aurora_bot.config import Config
from aurora_bot.db import Database, now, in_seconds
from aurora_bot.payments import CryptoPay, GatewayError, Payments
from aurora_bot.service import Shop


class OfflineAdminSession(AiohttpSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        return True


class AdminRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Database(str(Path(self.directory.name) / 'review.sqlite3'))
        await self.db.init()
        await self.db.register(101, 'alice', 'Alice')
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111',duration_days=0 WHERE id=1")
        self.shop = Shop(self.db)
        self.access = AccessManager(self.db, self.shop)
        self.storage = MemoryStorage()
        self.addAsyncCleanup(self.storage.close)
        self.state = FSMContext(self.storage, StorageKey(bot_id=123, chat_id=99, user_id=99))

    def message(self, text=None):
        return NS(text=text, from_user=NS(id=99, full_name='Admin'), chat=NS(id=99),
                  message_id=12, answer=AsyncMock())

    def call(self, data):
        return NS(data=data, from_user=NS(id=99), message=self.message(), answer=AsyncMock())

    def channel_post(self, chat_id: int):
        message = self.message()
        message.forward_origin = MessageOriginChannel(
            date=datetime.now(timezone.utc), chat=Chat(id=chat_id, type='channel', title='Новый канал'), message_id=7,
        )
        return message

    async def paid(self):
        order = await self.shop.create_order(101, 1, 'stars')
        await self.shop.settle_stars(order['id'], 101, order['amount_stars'], order['id'])
        return order, (await self.shop.purchases(101))[0]

    async def test_nontext_settings_input_does_not_erase_value(self):
        for key in ('project_name', 'support_url', 'reviews_url', 'partnership_contact'):
            with self.subTest(key=key):
                await self.db.set_setting(key, 'original')
                await self.state.set_state(admin.AdminState.settings_field)
                await self.state.update_data(key=key)
                message = self.message()
                await admin.settings_save(message, self.state, self.db)
                self.assertEqual((await self.db.setting(key))['value'], 'original')
                self.assertIsNotNone(await self.state.get_state())
                self.assertIn('текстом', message.answer.call_args.args[0])

    async def test_upgrade_settings_accept_fixed_amount_and_disable_offers(self):
        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.settings_start(self.call('adm:setting:upgrade_fixed_rub'), self.state, self.db)
            self.assertIn('Введите 0', screen.await_args.args[1])
            await admin.settings_save(self.message('-100'), self.state, self.db)
            self.assertEqual((await self.db.setting('upgrade_fixed_rub'))['value'], '0')
            saved = self.message('275')
            await admin.settings_save(saved, self.state, self.db)
            self.assertEqual((await self.db.setting('upgrade_fixed_rub'))['value'], '275')
            self.assertIsNone(await self.state.get_state())
            self.assertIn('ниже обычной цены', saved.answer.await_args.args[0])

            await admin.settings(self.call('adm:upgrade:0'), self.db)
            self.assertEqual((await self.db.setting('upgrade_enabled'))['value'], '0')
            self.assertIn('275 ₽', screen.await_args.args[1])
            buttons = [button.callback_data for row in screen.await_args.kwargs['reply_markup'].inline_keyboard
                       for button in row]
            self.assertIn('adm:upgrade:1', buttons)

            await admin.settings_start(self.call('adm:setting:upgrade_credit_pct'), self.state, self.db)
            await admin.settings_save(self.message('120'), self.state, self.db)
            self.assertEqual((await self.db.setting('upgrade_credit_pct'))['value'], '100')
            await admin.settings_save(self.message('60'), self.state, self.db)
            self.assertEqual((await self.db.setting('upgrade_credit_pct'))['value'], '60')
            await admin.settings_start(self.call('adm:setting:upgrade_credit_pct'), self.state, self.db)
            await admin.settings_save(self.message('-'), self.state, self.db)
            self.assertEqual((await self.db.setting('upgrade_credit_pct'))['value'], '100')

    async def test_dispatcher_enforces_admin_and_private_chat_guards(self):
        order, purchase = await self.paid()
        original_title = (await self.shop.get_tariff(1))['title']
        original_expiry = purchase['expires_at']
        session = OfflineAdminSession()
        bot = Bot('123:offline', session=session)
        config = Config('123:offline', frozenset({99}))
        payments = Payments(config, self.shop)
        dispatcher = Dispatcher(db=self.db, shop=self.shop, access=self.access,
                                config=config, payments=payments)
        routers = (admin.router, public.router)
        # aiogram has no public detach operation; restore global routers even when
        # another test previously attached them to its own Dispatcher.
        original_parents = [(router, router.parent_router,
                             router.parent_router.sub_routers.index(router) if router.parent_router else None)
                            for router in routers]
        for router, parent, _ in original_parents:
            if parent:
                parent.sub_routers.remove(router)
            router._parent_router = None
            dispatcher.include_router(router)

        def message(uid, chat_id, text='menu', *, from_bot=False):
            return {'message_id': 1, 'date': 1794220000,
                    'from': {'id': 123 if from_bot else uid, 'first_name': 'Tester', 'is_bot': from_bot},
                    'chat': {'id': chat_id, 'type': 'private' if chat_id > 0 else 'supergroup'}, 'text': text}

        async def feed(**fields):
            await dispatcher.feed_update(bot, Update.model_validate({'update_id': 1, **fields}))

        async def click(uid, chat_id, data):
            await feed(callback_query={'id': 'query', 'from': {'id': uid, 'first_name': 'Tester', 'is_bot': False},
                'chat_instance': 'test', 'message': message(uid, chat_id, from_bot=True), 'data': data})

        try:
            for uid, chat_id in ((101, 101), (99, -300)):
                with self.subTest(uid=uid, chat_id=chat_id):
                    context = dispatcher.fsm.get_context(bot=bot, chat_id=chat_id, user_id=uid)
                    await feed(message=message(uid, chat_id, '/admin'))
                    for data in ('adm:home', 'adm:tset:1:0', 'adm:tf:1:title', 'adm:grant:new',
                                 'adm:give:101', 'adm:payments', 'adm:crypto:token:0',
                                 'adm:crypto:enable:1', 'adm:media:export', f"adm:refundok:{order['id']}",
                                 f"adm:revokeok:{purchase['id']}"):
                        await click(uid, chat_id, data)
                        self.assertIsNone(await context.get_state())
                    await feed(message=message(uid, chat_id, '101 1 30'))
                    self.assertEqual((await self.shop.get_tariff(1))['title'], original_title)
                    self.assertEqual((await self.shop.get_tariff(1))['active'], 1)
                    self.assertEqual((await self.shop.order(order['id']))['status'], 'paid')
                    self.assertEqual((await self.shop.purchases(101))[0]['expires_at'], original_expiry)
                    self.assertEqual(len(await self.shop.purchases(101)), 1)
            self.assertEqual(session.calls, [])

            # Ordinary users still reach the real public catalog handler.
            await feed(message=message(101, 101, public.MENU_CATALOG))
            self.assertTrue(any(call.__api_method__ == 'sendMessage' for call in session.calls))

            # Positive control: the same admin form works for an admin in private.
            await click(99, 99, 'adm:tf:1:title')
            context = dispatcher.fsm.get_context(bot=bot, chat_id=99, user_id=99)
            self.assertEqual(await context.get_state(), admin.AdminState.tariff_field.state)
            await feed(message=message(99, 99, 'Updated product'))
            self.assertEqual((await self.shop.get_tariff(1))['title'], 'Updated product')
            self.assertIsNone(await context.get_state())
            self.assertFalse(any(call.__api_method__ == 'refundStarPayment' for call in session.calls))

            await click(99, 99, 'adm:media')
            self.assertIn('adm:media:export', [
                button.callback_data for row in session.calls[-1].reply_markup.inline_keyboard for button in row])
            await click(99, 99, 'adm:media:export')
            self.assertIn('пока нет загруженных медиа', session.calls[-1].text)

            await click(99, 99, 'adm:payments')
            panel = session.calls[-1]
            self.assertEqual(panel.__api_method__, 'sendRichMessage')
            self.assertIn('Платежи', panel.rich_message.html)
            self.assertIn('data="adm:crypto:token:0"', panel.rich_message.html)
            await click(99, 99, 'adm:payments:stars')
            self.assertTrue(any(call.__api_method__ == 'getStarTransactions' for call in session.calls))
            await click(99, 99, 'adm:crypto:token:0')
            self.assertEqual(await context.get_state(), admin.AdminState.crypto_token.state)
            token = '12345:merchant-secret'
            with patch.object(CryptoPay, 'check_connection', new_callable=AsyncMock) as verify:
                await feed(message=message(99, 99, token))
                self.assertEqual(payments.crypto.token, token)
                self.assertFalse(payments.crypto_enabled)
                self.assertIsNone(await context.get_state())
                await click(99, 99, 'adm:crypto:enable:1')
                self.assertTrue(payments.crypto_enabled)
                self.assertEqual(verify.await_count, 2)
            self.assertTrue(any(call.__api_method__ == 'deleteMessage' for call in session.calls))
            self.assertNotIn(token, repr(session.calls))
            reloaded = Payments(config, self.shop)
            self.assertTrue(reloaded.crypto_enabled)
            self.assertEqual(reloaded.crypto.token, token)
            await click(99, 99, 'adm:crypto:enable:0')
            self.assertFalse(payments.crypto_enabled)
            self.assertFalse(Payments(config, self.shop).crypto_enabled)
        finally:
            for router, _, _ in original_parents:
                if router in dispatcher.sub_routers:
                    dispatcher.sub_routers.remove(router)
                router._parent_router = None
            for router, parent, index in original_parents:
                if parent:
                    router._parent_router = parent
                    parent.sub_routers.insert(index, router)
            await dispatcher.fsm.close()
            await bot.session.close()

    async def test_media_export_reads_current_images_and_keeps_captions(self):
        await self.db.set_setting('catalog', 'Текст каталога', 'old-banner', 'photo')
        await self.db.set_setting('catalog', media_id='catalog-banner', media_type='photo')
        await self.db.set_setting('promo_push_text', 'Текст акции', 'promo-banner', 'photo')
        await self.db.execute("""UPDATE tariffs SET title='Товар & бонус', description='Описание товара',
            preview_description='Отдельное превью', media_id='cover', media_type='photo',
            preview_media_id='preview', preview_media_type='video', active=0 WHERE id=1""")
        long_caption = '💜' * 1100
        for i in range(8):
            await self.db.execute('''INSERT INTO reviews(media_id, media_type, caption, active, created_at)
                VALUES(?,?,?,0,?)''', (f'review-{i}', 'photo', long_caption if i == 0 else '<b>Отзыв</b>', now()))
        await self.db.execute('''INSERT INTO reviews(media_id, media_type, caption, created_at)
            VALUES('animated-review', 'animation', 'GIF с подписью', ?)''', (now(),))

        async def send_album(chat_id, *, media, protect_content):
            self.assertEqual(chat_id, 99)
            self.assertFalse(protect_content)
            return [NS(message_id=i) for i in range(1, len(media) + 1)]

        call = self.call('adm:media:export')
        call.bot = NS(send_media_group=AsyncMock(side_effect=send_album), send_message=AsyncMock(),
                      send_animation=AsyncMock(), send_photo=AsyncMock(), send_video=AsyncMock())
        await admin.media_export(call, self.db)

        albums = [request.kwargs['media'] for request in call.bot.send_media_group.await_args_list]
        self.assertEqual([len(album) for album in albums], [10, 2])
        exported = {media.media: media for album in albums for media in album}
        self.assertNotIn('old-banner', exported)
        self.assertIn('Текст каталога', exported['catalog-banner'].caption)
        self.assertIn('Текст акции', exported['promo-banner'].caption)
        self.assertIn('Товар &amp; бонус', exported['cover'].caption)
        self.assertIn('Описание товара', exported['cover'].caption)
        self.assertIn('Что внутри?', exported['preview'].caption)
        self.assertIn('Отдельное превью', exported['preview'].caption)
        self.assertEqual(exported['preview'].type, 'video')
        self.assertIn('<b>Отзыв</b>', exported['review-7'].caption)
        self.assertIn('Полная подпись', exported['review-0'].caption)
        reply, summary = call.bot.send_message.await_args_list
        self.assertIn(long_caption, reply.args[1])
        self.assertEqual(reply.kwargs['reply_parameters'].message_id, 5)
        self.assertIn('13 из 13', summary.args[1])
        self.assertEqual(call.bot.send_animation.await_args.args, (99, 'animated-review'))
        self.assertIn('GIF с подписью', call.bot.send_animation.await_args.kwargs['caption'])

    async def test_media_export_resends_valid_files_when_album_is_rejected(self):
        await self.db.set_setting('welcome', 'Приветствие', 'valid-photo', 'photo')
        await self.db.set_setting('catalog', 'Каталог', 'expired-photo', 'photo')

        async def send_photo(chat_id, photo, **kwargs):
            if photo == 'expired-photo':
                raise TelegramBadRequest(SendPhoto(chat_id=chat_id, photo=photo), 'wrong file identifier')
            return NS(message_id=1)

        call = self.call('adm:media:export')
        call.bot = NS(send_media_group=AsyncMock(side_effect=TelegramBadRequest(
            SendMediaGroup(chat_id=99, media=[]), 'wrong file identifier')),
            send_photo=AsyncMock(side_effect=send_photo), send_video=AsyncMock(),
            send_animation=AsyncMock(), send_message=AsyncMock())
        await admin.media_export(call, self.db)

        self.assertIn((99, 'valid-photo'), [request.args for request in call.bot.send_photo.await_args_list])
        summary = call.bot.send_message.await_args.args[1]
        self.assertIn('1 из 2', summary)
        self.assertIn('Не удалось отправить:\n1. Баннер · Каталог', summary)

    async def test_failed_crypto_check_preserves_active_credentials(self):
        config = Config('123:offline', frozenset({99}), cryptopay_token='configured-token',
                        allow_external_methods=True)
        payments = Payments(config, self.shop)
        with patch.object(CryptoPay, 'check_connection', new_callable=AsyncMock,
                          side_effect=GatewayError('test token rejected')):
            with self.assertRaises(GatewayError):
                await payments.configure_crypto(token='invalid-token', testnet=True)
        self.assertEqual(payments.crypto.token, 'configured-token')
        self.assertFalse(payments.crypto.testnet)
        self.assertTrue(payments.crypto_enabled)
        self.assertFalse(payments.crypto_settings_path.exists())

    async def test_refund_audit_failure_cannot_pause_access_or_call_telegram(self):
        order, _ = await self.paid()
        bot = NS(refund_star_payment=AsyncMock())
        with patch.object(self.db, 'audit', new_callable=AsyncMock,
                          side_effect=sqlite3.OperationalError('Audit unavailable')):
            with self.assertRaises(sqlite3.OperationalError):
                await admin.refund_confirmed(self.call(f"adm:refundok:{order['id']}"), self.shop, self.db, bot)
        saved = await self.shop.order(order['id'])
        self.assertEqual(saved['status'], 'paid')
        self.assertIsNone(saved['refund_requested_at'])
        bot.refund_star_payment.assert_not_awaited()

    async def test_project_name_limit_prevents_oversized_documents(self):
        await self.state.set_state(admin.AdminState.settings_field)
        await self.state.update_data(key='project_name')
        previous = (await self.db.setting('project_name'))['value']
        message = self.message('A' * 81)
        await admin.settings_save(message, self.state, self.db)
        self.assertEqual((await self.db.setting('project_name'))['value'], previous)
        self.assertIn('80', message.answer.call_args.args[0])

    async def test_duration_edit_rejects_concurrent_switch_to_static_links(self):
        snapshot = await self.shop.get_tariff(1)
        await self.db.execute("UPDATE tariffs SET channel_ids='',delivery_urls='[\"https://t.me/+Saved\"]' WHERE id=1")
        await self.state.set_state(admin.AdminState.tariff_field)
        await self.state.update_data(tid=1, field='duration_days')
        message = self.message('30')
        with patch.object(self.shop, 'get_tariff', AsyncMock(return_value=snapshot)):
            await admin.edit_field_save(message, self.state, self.db, NS(), self.shop)
        tariff = await self.shop.get_tariff(1)
        self.assertEqual(tariff['duration_days'], 0)
        self.assertIn('другой сессии', message.answer.call_args.args[0])

    async def test_static_links_edit_rejects_concurrent_duration_change(self):
        snapshot = await self.shop.get_tariff(1)
        await self.db.execute('UPDATE tariffs SET duration_days=30 WHERE id=1')
        await self.state.set_state(admin.AdminState.tariff_field)
        await self.state.update_data(tid=1, field='delivery')
        message = self.message('https://t.me/+Saved')
        with patch.object(self.shop, 'get_tariff', AsyncMock(return_value=snapshot)):
            await admin.edit_field_save(message, self.state, self.db, NS(), self.shop)
        tariff = await self.shop.get_tariff(1)
        self.assertEqual(tariff['delivery_urls'], '[]')
        self.assertEqual(tariff['duration_days'], 30)
        self.assertIn('другой сессии', message.answer.call_args.args[0])

    async def test_rebinding_retired_channel_by_id_allows_new_delivery_only(self):
        _, old_purchase = await self.paid()
        await self.db.execute("UPDATE purchases SET expires_at='2020-01-01' WHERE id=?", (old_purchase['id'],))
        await self.shop.replace_tariff_delivery(await self.shop.get_tariff(1), -100222,
                                                shared_url='https://t.me/+Replacement', actor=99)
        await self.state.set_data({'tid': 1, 'field': 'delivery'})
        with patch.object(admin, 'validate_sale_channels', AsyncMock()), patch.object(admin, 'tariff_screen', AsyncMock()):
            await admin.edit_field_save(self.message('-100111'), self.state, self.db, NS(), self.shop)
        await self.db.register(202)
        order = await self.shop.create_order(202, 1, 'stars')
        await self.shop.settle_stars(order['id'], 202, order['amount_stars'], 'rebound')
        fresh = (await self.shop.purchases(202))[0]
        self.assertEqual([g['chat_id'] for g in await self.shop.purchase_grants(fresh['id'])], [-100111])
        self.assertEqual(await self.shop.purchase_grants(old_purchase['id']), [])

    async def test_editing_shared_url_updates_mirrored_bundle_but_keeps_custom_link(self):
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111' WHERE id IN (2,5)")
        await self.db.execute("""INSERT INTO tariff_channel_links(tariff_id,chat_id,url) VALUES
            (1,-100111,'https://t.me/+Old'),(5,-100111,'https://t.me/+Old'),
            (2,-100111,'https://t.me/+Separate')""")
        await self.state.set_data({'tid': 1, 'field': 'buyer_link'})
        with patch.object(admin, 'validate_sale_channels', AsyncMock()), patch.object(admin, 'tariff_screen', AsyncMock()):
            await admin.edit_field_save(self.message('https://t.me/+Updated'), self.state, self.db, NS(), self.shop)
        rows = await self.db.read("""SELECT t.id, COALESCE(l.url,g.url) AS url FROM tariffs t
            LEFT JOIN tariff_channel_links l ON l.tariff_id=t.id AND l.chat_id=-100111
            LEFT JOIN product_channel_links g ON g.chat_id=-100111 WHERE t.id IN (1,2,5)""", many=True)
        self.assertEqual({r['id']: r['url'] for r in rows},
                         {1: 'https://t.me/+Updated', 2: 'https://t.me/+Separate', 5: 'https://t.me/+Updated'})

    async def test_delivery_cannot_be_cleared_during_concurrent_publication(self):
        await self.db.execute('UPDATE tariffs SET active=0 WHERE id=1')
        snapshot = await self.shop.get_tariff(1)
        await self.db.execute('UPDATE tariffs SET active=1 WHERE id=1')
        await self.state.set_state(admin.AdminState.tariff_field)
        await self.state.update_data(tid=1, field='delivery')
        message = self.message('-')
        with patch.object(self.shop, 'get_tariff', AsyncMock(return_value=snapshot)):
            await admin.edit_field_save(message, self.state, self.db, NS(), self.shop)
        self.assertEqual((await self.shop.get_tariff(1))['channel_ids'], '-100111')
        self.assertIn('другой сессии', message.answer.call_args.args[0])

    async def test_channel_replacement_wizard_renews_access_without_a_second_purchase(self):
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111,-100333' WHERE id=1")
        order, purchase = await self.paid()
        await self.db.register(202)
        pending = await self.shop.create_order(202, 1, 'stars')
        await self.db.execute("INSERT INTO product_channel_links VALUES(-100222,'https://t.me/+OtherProduct')")
        new_url = 'https://t.me/+NewChannel'
        bot = NS(
            id=123, get_chat=AsyncMock(return_value=NS(type='channel', username=None, active_usernames=[])),
            get_chat_member=AsyncMock(return_value=NS(status='administrator', can_invite_users=True,
                                                     can_restrict_members=True)),
            create_chat_invite_link=AsyncMock(), send_message=AsyncMock(), ban_chat_member=AsyncMock(),
        )
        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.tariff_delivery_preview(self.call('adm:dpreview:1'), self.shop, self.db)
            self.assertIn('Персональные приглашения появятся после оплаты', screen.await_args.args[1])
            preview_buttons = [button for row in screen.await_args.kwargs['reply_markup'].inline_keyboard
                               for button in row]
            self.assertFalse(any(button.url or 'Войти' in button.text for button in preview_buttons))
            await admin.delivery_replace_start(self.call('adm:dreplace:1'), self.state, self.shop)
            self.assertIn('шаг 1 из 2', screen.await_args.args[1])
            self.assertNotIn('Что заменить?', screen.await_args.args[1])
            message = self.message(new_url)
            await admin.delivery_replace_input(message, self.state, bot, self.shop)
            self.assertIn('шаг 2 из 2', message.answer.await_args.args[0])
            self.assertEqual((await self.shop.get_tariff(1))['channel_ids'], '-100111,-100333')
            bot.get_chat_member.return_value.can_restrict_members = False
            post = self.channel_post(-100222)
            await admin.delivery_replace_input(post, self.state, bot, self.shop)
            self.assertIn('права', post.answer.await_args.args[0])
            self.assertEqual((await self.shop.get_tariff(1))['channel_ids'], '-100111,-100333')
            bot.get_chat_member.return_value.can_restrict_members = True
            await admin.delivery_replace_input(post, self.state, bot, self.shop)
            self.assertIn('Привязан канал', screen.await_args.args[1])
            await admin.tariff_delivery_preview(self.call('adm:dpreview:1'), self.shop, self.db)
            self.assertIn('Оплата подтверждена', screen.await_args.args[1])
            rows = screen.await_args.kwargs['reply_markup'].inline_keyboard
            self.assertEqual([button.url for row in rows for button in row if button.url], [new_url])
            self.assertTrue(any(button.callback_data == 'adm:deliverypreviewinfo' for row in rows for button in row))
        bot.create_chat_invite_link.assert_not_awaited()
        self.assertEqual((await self.shop.get_tariff(1))['channel_ids'], '-100222')
        self.assertEqual((await self.shop.purchases(101))[0]['expires_at'], purchase['expires_at'])
        self.assertEqual((await self.shop.order(order['id']))['amount_stars'], order['amount_stars'])
        grants = await self.shop.purchase_grants(purchase['id'])
        self.assertEqual({g['chat_id'] for g in grants}, {-100222})
        self.assertEqual(next(g['shared_url'] for g in grants if g['chat_id'] == -100222), new_url)
        self.assertEqual((await self.db.read('SELECT url FROM product_channel_links WHERE chat_id=-100222'))['url'],
                         'https://t.me/+OtherProduct')
        self.assertEqual(json.loads((await self.shop.order(pending['id']))['channels']), [-100222])
        self.assertTrue(await self.shop.authorize_stars(pending['id'], 202, pending['amount_stars'], 'after-swap'))
        self.assertTrue(await self.db.paid_channel(-100333))

        request = NS(chat=NS(id=-100111), from_user=NS(id=101), user_chat_id=101,
                     invite_link=None, approve=AsyncMock(), decline=AsyncMock())
        await public.join_request(request, bot, self.db, self.access)
        request.decline.assert_awaited_once()
        self.assertIn('Канал обновился', bot.send_message.await_args.args[1])
        event = NS(chat=request.chat, date=datetime.now(timezone.utc), old_chat_member=NS(status='left'),
                   new_chat_member=NS(status='member', user=NS(id=101, is_bot=False)))
        await public.member_left(event, self.db, self.access, bot)
        bot.ban_chat_member.assert_awaited_once()
        request.chat.id = -100222
        self.assertEqual(await self.access.on_join_request(request), 'approved')
        request.approve.assert_awaited_once()
        admin_request = NS(chat=request.chat, from_user=NS(id=99), user_chat_id=99,
                           invite_link=None, approve=AsyncMock(), decline=AsyncMock())
        await public.join_request(admin_request, bot, self.db, self.access, Config('123:mock', frozenset({99})))
        admin_request.approve.assert_not_awaited()
        admin_request.decline.assert_awaited_once()
        self.assertIn('Для проверки автоматического входа', bot.send_message.await_args.args[1])

        user = NS(id=101, username='alice', full_name='Alice')
        call = self.call('accesses')
        call.from_user = user
        with patch.object(public, 'send_section', new_callable=AsyncMock) as section, \
                patch.object(public, 'refresh_project_menu', new_callable=AsyncMock):
            await public._send_profile(call.message, user, self.shop, self.db, Config('123:mock', frozenset({99})))
            self.assertEqual(section.await_args.kwargs['markup'].inline_keyboard[0][0].callback_data, 'accesses')
            await public.my_accesses(call, self.shop)
            call.data = section.await_args.kwargs['markup'].inline_keyboard[0][0].callback_data
            self.assertEqual(call.data, f"access_card:{purchase['id']}")
            await public.access_card(call, self.shop)
            links = [button.url for row in section.await_args.kwargs['markup'].inline_keyboard for button in row
                     if button.url]
            self.assertEqual(links, [new_url])

        await self.db.execute("UPDATE tariffs SET channel_ids='-100111',active=1 WHERE id=2")
        separate = await self.shop.create_order(101, 2, 'stars')
        await self.shop.settle_stars(separate['id'], 101, separate['amount_stars'], separate['id'])
        request.chat.id = -100111
        self.assertEqual(await self.access.on_join_request(request), 'approved')
        await public.member_left(event, self.db, self.access, bot)
        bot.ban_chat_member.assert_awaited_once()

    async def test_single_channel_wizard_rotates_its_link_without_changing_grants(self):
        _, purchase = await self.paid()
        grant = (await self.shop.purchase_grants(purchase['id']))[0]
        await self.db.execute('INSERT INTO corrected_access_links(grant_id,url) VALUES(?,?)',
                              (grant['id'], 'https://t.me/+Wrong'))
        bot = NS(
            id=123, get_chat=AsyncMock(return_value=NS(type='channel', username=None, active_usernames=[])),
            get_chat_member=AsyncMock(return_value=NS(status='administrator', can_invite_users=True,
                                                     can_restrict_members=True)),
        )
        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.delivery_replace_start(self.call('adm:dreplace:1'), self.state, self.shop)
            self.assertIn('шаг 1 из 2', screen.await_args.args[1])
            await admin.delivery_replace_input(self.message('https://t.me/+Rotated'), self.state, bot, self.shop)
            await admin.delivery_replace_input(self.channel_post(-100111), self.state, bot, self.shop)
        refreshed, = await self.shop.purchase_grants(purchase['id'])
        self.assertEqual(refreshed['id'], grant['id'])
        self.assertEqual(refreshed['shared_url'], 'https://t.me/+Rotated')

    async def test_pending_refund_is_not_shown_as_active_access(self):
        order, purchase = await self.paid()
        await self.db.execute('UPDATE orders SET refund_requested_at=? WHERE id=?', (now(), order['id']))
        record = await admin.purchase_record(self.db, purchase['id'])
        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.purchase_details(self.call(''), self.db, record)
            self.assertIn('Возврат проверяется', screen.call_args.args[1])
            self.assertNotIn('Состояние <b>Активен</b>', screen.call_args.args[1])
            user = await self.db.read('SELECT * FROM users WHERE user_id=101')
            await admin.user_details(self.call(''), self.db, user)
            self.assertIn('активных доступов <b>0</b>', screen.call_args.args[1])
            await admin.grant_menu(self.call('adm:grants'), self.db)
            data = [button.callback_data for row in screen.call_args.kwargs['reply_markup'].inline_keyboard for button in row]
            self.assertNotIn(f"adm:purchase:{purchase['id']}", data)
            await admin.order_details(self.call(''), self.db, await self.shop.order(order['id']))
            self.assertIn('приостановлена на время возврата', screen.call_args.args[1])

    async def test_failed_member_removal_is_visible_and_can_be_retried(self):
        order, purchase = await self.paid()
        await self.db.execute("UPDATE purchases SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?", (purchase['id'],))
        await self.db.execute("""UPDATE grants SET state='joined',revoke_retry_at='2999-01-01T00:00:00+00:00',
            last_error='Missing administrator rights' WHERE purchase_id=?""", (purchase['id'],))
        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.grant_menu(self.call('adm:grants:errors:0'), self.db)
            buttons = [button.callback_data for row in screen.call_args.kwargs['reply_markup'].inline_keyboard for button in row]
            self.assertIn(f"adm:purchase:{purchase['id']}", buttons)
            record = await admin.purchase_record(self.db, purchase['id'])
            await admin.purchase_details(self.call(''), self.db, record)
            self.assertIn('Не удалось исключить', screen.call_args.args[1])
            self.assertIn('Missing administrator rights', screen.call_args.args[1])
            buttons = [button.callback_data for row in screen.call_args.kwargs['reply_markup'].inline_keyboard for button in row]
            self.assertIn(f"adm:retryrevoke:{purchase['id']}", buttons)
            await admin.retry_revocation(self.call(f"adm:retryrevoke:{purchase['id']}"), self.db, self.access)
        self.assertIsNone((await self.db.read('SELECT revoke_retry_at FROM grants WHERE purchase_id=?', (purchase['id'],)))['revoke_retry_at'])
        await self.db.execute("UPDATE purchases SET expires_at=NULL WHERE id=?", (purchase['id'],))
        await self.db.execute("UPDATE grants SET revoke_retry_at='2999-01-01T00:00:00+00:00' WHERE purchase_id=?", (purchase['id'],))
        with patch.object(admin, 'screen', new_callable=AsyncMock):
            await admin.retry_revocation(self.call(f"adm:retryrevoke:{purchase['id']}"), self.db, self.access)
        self.assertIsNotNone((await self.db.read('SELECT revoke_retry_at FROM grants WHERE purchase_id=?', (purchase['id'],)))['revoke_retry_at'])

    async def test_manual_payment_decision_keeps_updated_order_navigation(self):
        order = await self.shop.create_order(101, 1, 'manual')
        await self.shop.manual_review(order['id'], 101)
        with patch.object(admin, 'order_details', new_callable=AsyncMock) as details:
            await admin.approve_manual(self.call(f"adm:approve:{order['id']}"), self.shop, self.db)
            self.assertEqual(details.call_args.args[2]['status'], 'paid')
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE order_id=?', (in_seconds(-1), order['id']))
        second = await self.shop.create_order(101, 1, 'manual')
        await self.shop.manual_review(second['id'], 101)
        with patch.object(admin, 'order_details', new_callable=AsyncMock) as details:
            await admin.reject_manual(self.call(f"adm:reject:{second['id']}"), self.db, NS(send_message=AsyncMock()))
            self.assertEqual(details.call_args.args[2]['status'], 'failed')

    async def test_broadcast_sends_the_confirmed_copy_instead_of_mutable_original(self):
        await self.db.execute('UPDATE users SET broadcast_opt_in=1 WHERE user_id=101')
        message = self.message('Original announcement')
        message.answer.return_value = NS(message_id=333)
        bot = NS(copy_message=AsyncMock(return_value=NS(message_id=222)))
        await self.state.set_state(admin.AdminState.broadcast)
        await self.state.update_data(broadcast_segment='all')
        await admin.broadcast_preview(message, self.state, self.db, bot)
        self.assertEqual((await self.state.get_data())['broadcast_msg_id'], 222)
        call = self.call('adm:sendbroadcast')
        call.message.message_id = 333
        progress = NS(message_id=999, edit_text=AsyncMock())
        call.message.answer.return_value = progress
        bot.copy_message.reset_mock()
        with patch.object(admin.asyncio, 'sleep', new_callable=AsyncMock):
            await admin.broadcast_send(call, self.state, self.db, bot)
            await asyncio.gather(*(t for t, _ in list(admin._ACTIVE_BROADCASTS.values())))
        bot.copy_message.assert_awaited_once_with(101, 99, 222, protect_content=True)
        self.assertIsNone(await self.state.get_state())

    async def test_broadcast_does_not_send_when_the_draft_has_no_segment(self):
        call = self.call('adm:sendbroadcast')
        call.message.message_id = 333
        bot = NS(copy_message=AsyncMock())
        await self.state.set_state(admin.AdminState.broadcast_confirm)
        await self.state.update_data(broadcast_confirmation_id=333)

        await admin.broadcast_send(call, self.state, self.db, bot)

        self.assertTrue(call.answer.await_args.kwargs['show_alert'])
        self.assertIsNone(await self.state.get_state())
        call.message.answer.assert_not_awaited()
        bot.copy_message.assert_not_awaited()

    async def test_second_admin_cannot_start_a_broadcast_while_first_is_starting(self):
        first = self.call('adm:sendbroadcast')
        second = self.call('adm:ppush:blastgo')
        second.from_user.id = 100
        started = asyncio.Event()
        continue_starting = asyncio.Event()

        async def show_progress(*args, **kwargs):
            started.set()
            await continue_starting.wait()
            return NS(message_id=999, edit_text=AsyncMock())

        first.message.answer.side_effect = show_progress
        state = NS(get_data=AsyncMock(return_value={
            'broadcast_confirmation_id': first.message.message_id,
            'broadcast_segment': 'all',
            'broadcast_chat_id': 99,
            'broadcast_msg_id': 222,
        }), clear=AsyncMock())
        bot = NS(copy_message=AsyncMock())
        worker = AsyncMock()
        with patch.object(admin, '_run_broadcast', worker), patch.object(admin, '_ACTIVE_BROADCASTS', {}):
            starting = asyncio.create_task(admin.broadcast_send(first, state, self.db, bot))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                await admin.promo_push_blast_go(second, self.db, bot)
                self.assertTrue(second.answer.await_args.kwargs['show_alert'])
                second.message.answer.assert_not_awaited()
            finally:
                continue_starting.set()
                await starting
                await asyncio.gather(*(task for task, _ in admin._ACTIVE_BROADCASTS.values()))
        worker.assert_awaited_once()

    async def test_invalid_section_html_is_rejected_before_saving(self):
        await self.db.set_setting('info', '<b>Original</b>')
        await self.state.set_state(admin.AdminState.section_field)
        await self.state.update_data(section='info', field='text')
        message = self.message('<b>Unclosed text')
        await admin.section_edit_save(message, self.state, self.db)
        self.assertEqual((await self.db.setting('info'))['value'], '<b>Original</b>')
        self.assertIn('Текст не сохранён', message.answer.call_args.args[0])
        self.assertIsNotNone(await self.state.get_state())
        message.text = '<b>Valid {project_name}</b>'
        await admin.section_edit_save(message, self.state, self.db)
        self.assertEqual((await self.db.setting('info'))['value'], message.text)
        self.assertIsNone(await self.state.get_state())

    async def test_readiness_reports_missing_product_photo(self):
        await self.db.set_setting('support_url', 'https://t.me/support')
        await self.db.execute('UPDATE tariffs SET active=0 WHERE id!=1')
        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.readiness(self.call('adm:health'), self.shop, self.db, NS())
        self.assertIn('Загрузите фото или видео товара', screen.call_args.args[1])

    async def test_shortcut_creation_keeps_valid_fields_when_delivery_needs_correction(self):
        await self.state.set_state(admin.AdminState.tariff_new)
        await self.state.update_data(values={})
        message = self.message('VIP|Description|900|350|0|invalid-delivery')
        await admin.new_tariff_save(message, self.state, self.db, NS(), self.shop)
        self.assertEqual((await self.state.get_data())['values'], {
            'title': 'VIP', 'description': 'Description', 'stars': 350, 'rub': 900, 'duration_days': 0})
        message.text = 'https://t.me/+Saved'
        with patch.object(admin, 'tariff_screen', new_callable=AsyncMock):
            await admin.new_tariff_save(message, self.state, self.db, NS(), self.shop)
        tariff = await self.db.read("SELECT * FROM tariffs WHERE title='VIP'")
        self.assertEqual(tariff['active'], 0)
        self.assertEqual(tariff['delivery_urls'], '["https://t.me/+Saved"]')
        self.assertIsNone(await self.state.get_state())

    async def test_segmented_broadcasts_and_whales_tab(self):
        # Seed cold (202), entry buyer (101: 240 RUB), whale (303: ULTRA VIP 1190 RUB + LTV)
        await self.db.register(202, 'cold', 'Cold')
        await self.db.register(303, 'whale', 'Whale')
        await self.db.register(404, 'admingrant', 'Free')
        await self.db.execute("UPDATE tariffs SET channel_ids='-100222',duration_days=0,active=1 WHERE id=5")

        o_entry = await self.shop.create_order(101, 1, 'stars')
        await self.shop.settle_stars(o_entry['id'], 101, o_entry['amount_stars'], 'bcast-entry')
        o_whale = await self.shop.create_order(303, 5, 'stars')
        await self.shop.settle_stars(o_whale['id'], 303, o_whale['amount_stars'], 'bcast-whale')
        o_free = await self.shop.create_order(404, 1, 'admin', duration_days=7)
        await self.shop.settle(o_free['id'], 'admin')

        # Top LTV whales tab shows 303 first (1190), then 101 (240), excluding cold (202) and free grant (404)
        with patch.object(admin, 'screen', new_callable=AsyncMock) as scr:
            await admin.user_list(self.call('adm:users:whales:0'), self.db)
            whale_btns = [btn.callback_data for row in scr.await_args.kwargs['reply_markup'].inline_keyboard
                          for btn in row if btn.callback_data and btn.callback_data.startswith('adm:user:')]
            self.assertEqual(whale_btns, ['adm:user:303', 'adm:user:101'])

        # Segmented broadcasts deliver strictly to each segment
        for seg, expected_ids in (('cold', [202, 404]), ('entry', [101]), ('whales', [303])):
            await self.state.clear()
            with patch.object(admin, 'screen', new_callable=AsyncMock):
                await admin.broadcast_choose_segment(self.call(f'adm:bcast:seg:{seg}'), self.state, self.db)
            bcast_bot = NS(copy_message=AsyncMock(side_effect=[NS(message_id=777)] + [True] * 10))
            msg = self.message(f'Promo for {seg}')
            msg.answer.return_value = NS(message_id=888)
            await admin.broadcast_preview(msg, self.state, self.db, bcast_bot)
            confirm = self.call('adm:sendbroadcast')
            confirm.message.message_id = 888
            confirm.message.answer.return_value = NS(message_id=999, edit_text=AsyncMock())
            with patch.object(admin.asyncio, 'sleep', new_callable=AsyncMock):
                await admin.broadcast_send(confirm, self.state, self.db, bcast_bot)
                await asyncio.gather(*(t for t, _ in list(admin._ACTIVE_BROADCASTS.values())))
            sent_to = [c.args[0] for c in bcast_bot.copy_message.await_args_list[1:]]
            self.assertEqual(sent_to, expected_ids, f'segment={seg}')

    async def test_admin_queues_tier_toggle_and_nonblocking_broadcast_stop(self):
        await self.db.execute("UPDATE tariffs SET channel_ids='-100555' WHERE id=1")
        o = await self.shop.create_order(101, 1, 'stars')
        await self.shop.settle_stars(o['id'], 101, o['amount_stars'], 'chg-adm-q')

        with patch.object(admin, 'screen', new_callable=AsyncMock) as scr:
            await admin.admin_home(self.call('adm:home'), self.db)
            home_btns = [b.text for row in scr.await_args.kwargs['reply_markup'].inline_keyboard for b in row]
            self.assertFalse(any('Стол заказов' in t or 'Счета' in t for t in home_btns))

            # Tier toggle on tariff #1: '' -> 'ultra' -> 'diamond' -> 'regular'
            for expected in ('ultra', 'diamond', 'regular'):
                await admin.tariff_cycle_tier(self.call('adm:ttier:1'), self.shop, self.db)
                self.assertEqual((await self.shop.get_tariff(1))['tier'], expected)

            # Explicit 'regular' suppresses title-based upgrade matching on ULTRA-titled tariff #5
            await self.db.execute("UPDATE tariffs SET channel_ids='-100555' WHERE id=5")
            await admin.tariff_cycle_tier(self.call('adm:ttier:5'), self.shop, self.db)  # ultra -> diamond
            await admin.tariff_cycle_tier(self.call('adm:ttier:5'), self.shop, self.db)  # diamond -> regular
            self.assertEqual((await self.shop.get_tariff(5))['tier'], 'regular')
            self.assertNotIn(5, {item['tariff']['id'] for item in await self.shop.upgrade_offers(101)})

        # 2. Non-blocking broadcast starts in background and stops cleanly on adm:bcast:stop
        for uid in (202, 303, 404):
            await self.db.register(uid)
        with patch.object(admin, 'screen', new_callable=AsyncMock):
            await admin.broadcast_choose_segment(self.call('adm:bcast:seg:all'), self.state, self.db)
        msg = self.message('Test campaign')
        msg.answer.return_value = NS(message_id=901)
        bcast_bot = NS(copy_message=AsyncMock(side_effect=[NS(message_id=777)] + [True] * 10))
        await admin.broadcast_preview(msg, self.state, self.db, bcast_bot)
        bcast_bot.copy_message.reset_mock()

        first_sent = asyncio.Event()
        release_sleep = asyncio.Event()

        async def slow_copy(*args, **kwargs):
            first_sent.set()
            return True

        async def gated_sleep(_):
            await release_sleep.wait()

        bcast_bot.copy_message.side_effect = slow_copy
        confirm = self.call('adm:sendbroadcast')
        confirm.message.message_id = 901
        progress = NS(message_id=999, edit_text=AsyncMock())
        confirm.message.answer.return_value = progress

        with patch.object(admin.asyncio, 'sleep', side_effect=gated_sleep):
            await admin.broadcast_send(confirm, self.state, self.db, bcast_bot)
            self.assertIn(99, admin._ACTIVE_BROADCASTS)
            await asyncio.wait_for(first_sent.wait(), timeout=2)
            stop_call = self.call('adm:bcast:stop')
            await admin.broadcast_stop(stop_call, self.db)
            release_sleep.set()
            await asyncio.gather(*(t for t, _ in list(admin._ACTIVE_BROADCASTS.values())))

        self.assertEqual(bcast_bot.copy_message.await_count, 1)
        self.assertIn('Рассылка остановлена', progress.edit_text.await_args.args[0])
        self.assertNotIn(99, admin._ACTIVE_BROADCASTS)

    async def test_easy_section_editing_copy_rich_entities_and_reset(self):
        from datetime import datetime, timezone
        from aiogram.types import Chat, Message, MessageEntity, User
        from aurora_bot.db import DEFAULT_SETTINGS

        # 1. List shows media & >950 warning badges
        await self.db.set_setting('welcome', 'W' * 960, media_id='wphoto', media_type='photo')
        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.sections(self.call('adm:sections'), self.db)
        markup = screen.await_args.kwargs['reply_markup']
        btn_texts = [row[0].text for row in markup.inline_keyboard]
        self.assertTrue(any('Приветствие (новый пользователь)' in t and '🖼' in t and '⚠️' in t for t in btn_texts))

        # 2. Section card shows full template (>600 chars) in <pre>, length warning & reset button
        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.section_card(self.call('adm:section:welcome'), self.db)
        card_text = screen.await_args.args[1]
        card_kb = screen.await_args.kwargs['reply_markup']
        self.assertIn(f"<pre>{'W' * 960}</pre>", card_text)
        self.assertIn('960 / 950', card_text)
        self.assertTrue(any(btn.callback_data == 'adm:sreset:welcome'
                            for row in card_kb.inline_keyboard for btn in row))

        # 3. Edit start shows current template for 1-tap copy and variable hints
        edit_call = self.call('adm:sf:join_welcome:text')
        await admin.section_edit_start(edit_call, self.state, self.db)
        prompt_text = edit_call.message.answer.await_args.args[0]
        self.assertIn('<pre>', prompt_text)
        self.assertIn('{channel}', prompt_text)
        self.assertIn('Можно оформлять прямо в Telegram', prompt_text)

        # 4. Rich Telegram entities (+ raw '&') convert cleanly to Telegram HTML on save
        real_msg = Message(
            message_id=50,
            date=datetime.now(timezone.utc),
            chat=Chat(id=99, type='private'),
            from_user=User(id=99, is_bot=False, first_name='Admin'),
            text='Привет {name} & канал {channel}',
            entities=[MessageEntity(type='bold', offset=0, length=6)],
        )
        expected_html = admin._extract_section_html(real_msg)
        self.assertEqual(expected_html, '<b>Привет</b> {name} &amp; канал {channel}')
        rich_msg = NS(
            text=real_msg.text,
            entities=real_msg.entities,
            html_text=real_msg.html_text,
            photo=None,
            video=None,
            from_user=NS(id=99),
            answer=AsyncMock(),
        )
        await admin.section_edit_save(rich_msg, self.state, self.db)
        self.assertEqual((await self.db.setting('join_welcome'))['value'], expected_html)
        saved_reply = rich_msg.answer.await_args.args[0]
        saved_kb = rich_msg.answer.await_args.kwargs['reply_markup']
        self.assertIn('Длина:', saved_reply)
        self.assertTrue(any(btn.callback_data == 'adm:spreview:join_welcome'
                            for row in saved_kb.inline_keyboard for btn in row))
        self.assertIsNone(await self.state.get_state())

        # 5. Raw HTML containing an auto-detected 'url' entity stays raw HTML (not double-escaped)
        await self.state.set_state(admin.AdminState.section_field)
        await self.state.update_data(section='help', field='text')
        raw_html = 'Помощь {project_name}: <a href="https://t.me/{bot_username}?start=privacy">Конфиденциальность</a>'
        url_msg = NS(
            text=raw_html,
            entities=[MessageEntity(type='url', offset=29, length=46)],
            html_text='double-escaped-should-not-be-used',
            photo=None,
            video=None,
            from_user=NS(id=99),
            answer=AsyncMock(),
        )
        await admin.section_edit_save(url_msg, self.state, self.db)
        self.assertEqual((await self.db.setting('help'))['value'], raw_html)

        # 6. Two-step reset restores DEFAULT_SETTINGS while keeping banner media intact
        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.section_reset(self.call('adm:sreset:welcome'), self.db)
        self.assertIn('Сбросить текст раздела', screen.await_args.args[1])
        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.section_reset(self.call('adm:sreset:welcome:yes'), self.db)
        restored = await self.db.setting('welcome')
        self.assertEqual(restored['value'], DEFAULT_SETTINGS['welcome'])
        self.assertEqual((restored['media_id'], restored['media_type']), ('wphoto', 'photo'))

    async def test_tariff_card_and_preview_support_photo_and_video(self):
        from aurora_bot.ui import has_product_photo, tariff_view_media

        tid = 1
        await self.db.execute("UPDATE tariffs SET active=0, channel_ids='-100111' WHERE id=?", (tid,))

        with patch.object(admin, 'screen', new_callable=AsyncMock):
            # 1. Attach VIDEO as product card cover and publish
            await admin.tariff_media_start(self.call(f'adm:tm:{tid}'), self.state, self.shop)
            self.assertEqual((await self.state.get_data()).get('media_target'), 'cover')
            vid_msg = NS(
                from_user=NS(id=99),
                photo=None,
                video=NS(file_id='card-video-1'),
                text=None,
                answer=AsyncMock(),
            )
            await admin.tariff_media_save(vid_msg, self.state, self.db, self.shop)
        t = await self.shop.get_tariff(tid)
        self.assertEqual((t['media_id'], t['media_type']), ('card-video-1', 'video'))
        self.assertTrue(has_product_photo(t))

        bot = NS(
            get_chat=AsyncMock(return_value=NS(type='channel', title='C', username=None, active_usernames=None)),
            get_chat_member=AsyncMock(return_value=NS(status='administrator', can_invite_users=True, can_restrict_members=True)),
        )
        bot.id = 777
        with patch.object(admin, 'screen', new_callable=AsyncMock):
            await admin.tariff_publish(self.call(f'adm:tset:{tid}:1'), self.shop, self.db, bot)
        self.assertEqual((await self.shop.get_tariff(tid))['active'], 1)

        # 2. Attach separate PHOTO to "Что внутри?" (adm:tpm) and verify separate rendering vs fallback
        with patch.object(admin, 'screen', new_callable=AsyncMock):
            await admin.tariff_media_start(self.call(f'adm:tpm:{tid}'), self.state, self.shop)
            self.assertEqual((await self.state.get_data()).get('media_target'), 'preview')
            photo_msg = NS(
                from_user=NS(id=99),
                photo=[NS(file_id='inside-photo-1')],
                video=None,
                text=None,
                answer=AsyncMock(),
            )
            await admin.tariff_media_save(photo_msg, self.state, self.db, self.shop)
        t = await self.shop.get_tariff(tid)
        self.assertEqual(tariff_view_media(t, details=False), ('card-video-1', 'video'))
        self.assertEqual(tariff_view_media(t, details=True), ('inside-photo-1', 'photo'))

        def user_call(cb_data: str):
            return NS(
                data=cb_data,
                from_user=NS(id=202, username='u202', full_name='U202'),
                message=self.message(),
                answer=AsyncMock(),
            )

        with patch.object(public, 'send_section', new_callable=AsyncMock) as user_send:
            await public.tariff_card(user_call(f'tariff:{tid}'), self.shop)
            self.assertEqual(
                (user_send.await_args.args[1]['media_id'], user_send.await_args.args[1]['media_type']),
                ('card-video-1', 'video'),
            )
            await public.tariff_preview(user_call(f'preview:{tid}'), self.shop)
            self.assertEqual(
                (user_send.await_args.args[1]['media_id'], user_send.await_args.args[1]['media_type']),
                ('inside-photo-1', 'photo'),
            )

        with patch.object(admin, 'send_section', new_callable=AsyncMock) as adm_send:
            await admin.tariff_preview_admin(self.call(f'adm:tpreview:{tid}:details'), self.shop)
            self.assertEqual(
                (adm_send.await_args.args[1]['media_id'], adm_send.await_args.args[1]['media_type']),
                ('inside-photo-1', 'photo'),
            )

        # 3. Preview video can also be attached and cleared while product stays published
        with patch.object(admin, 'screen', new_callable=AsyncMock):
            await admin.tariff_media_start(self.call(f'adm:tpm:{tid}'), self.state, self.shop)
            prev_vid = NS(
                from_user=NS(id=99),
                photo=None,
                video=NS(file_id='inside-video-2'),
                text=None,
                answer=AsyncMock(),
            )
            await admin.tariff_media_save(prev_vid, self.state, self.db, self.shop)
        self.assertEqual(tariff_view_media(await self.shop.get_tariff(tid), details=True), ('inside-video-2', 'video'))

        with patch.object(admin, 'screen', new_callable=AsyncMock):
            await admin.tariff_media_start(self.call(f'adm:tpm:{tid}'), self.state, self.shop)
            clear_msg = NS(from_user=NS(id=99), photo=None, video=None, text='удалить', answer=AsyncMock())
            await admin.tariff_media_save(clear_msg, self.state, self.db, self.shop)
        self.assertEqual(tariff_view_media(await self.shop.get_tariff(tid), details=True), ('card-video-1', 'video'))

        # 4. GIF/animation upload + send_section dispatch + active-cover hint + >950 caption warning
        from aurora_bot.ui import send_section

        with patch.object(admin, 'screen', new_callable=AsyncMock):
            await admin.tariff_media_start(self.call(f'adm:tpm:{tid}'), self.state, self.shop)
            gif_msg = NS(
                from_user=NS(id=99),
                photo=None,
                video=None,
                animation=NS(file_id='inside-gif-3'),
                text=None,
                answer=AsyncMock(),
            )
            await admin.tariff_media_save(gif_msg, self.state, self.db, self.shop)
        t_gif = await self.shop.get_tariff(tid)
        self.assertEqual(tariff_view_media(t_gif, details=True), ('inside-gif-3', 'animation'))

        fake_msg = NS(answer_animation=AsyncMock())
        await send_section(fake_msg, {'value': 'Short preview caption', 'media_id': 'inside-gif-3', 'media_type': 'animation'})
        fake_msg.answer_animation.assert_awaited_once()

        with patch.object(admin, 'screen', new_callable=AsyncMock):
            await admin.tariff_media_start(self.call(f'adm:tm:{tid}'), self.state, self.shop)
            bad_msg = NS(from_user=NS(id=99), photo=None, video=None, animation=None, text='not media', answer=AsyncMock())
            await admin.tariff_media_save(bad_msg, self.state, self.db, self.shop)
            self.assertNotIn('удалить', bad_msg.answer.await_args.args[0])

        await self.db.execute('UPDATE tariffs SET description=? WHERE id=?', ('D' * 900, tid))
        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.tariff_details(self.call(f'adm:t:{tid}'), self.shop)
        self.assertIn('Превышен лимит подписи с медиа', screen.await_args.args[1])

    async def test_admin_warnings_for_unlinked_active_tariff_and_hidden_review_pushes(self):
        await self.db.execute("UPDATE tariffs SET active=1, channel_ids='', delivery_urls='[]', allow_no_channel=0 WHERE id=3")
        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.tariff_details(self.call('adm:t:3'), self.shop)
        self.assertIn('без привязанного канала', screen.await_args.args[1])

        await self.db.set_setting('review_push_enabled', '1')
        await self.db.set_setting('reviews_visible', '0')
        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.review_push_home(self.call('adm:rpush'), self.db)
        self.assertIn('Показ отзывов скрыт в настройках — авто-пуши сейчас на паузе', screen.await_args.args[1])

    async def test_admin_saves_stars_and_ruble_prices_independently(self):
        await self.db.execute('UPDATE tariffs SET rub=240, stars=125 WHERE id=1')
        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.edit_field_start(self.call('adm:tf:1:stars'), self.state, self.shop)
            self.assertNotIn('курсу', screen.await_args.args[1])
            await admin.edit_field_save(self.message('370'), self.state, self.db, NS(), self.shop)
            tariff = await self.shop.get_tariff(1)
            self.assertEqual((tariff['stars'], tariff['rub']), (370, 240))
            self.assertNotIn('Перекос цены', screen.await_args.args[1])
            await admin.edit_field_start(self.call('adm:tf:1:rub'), self.state, self.shop)
            await admin.edit_field_save(self.message('900'), self.state, self.db, NS(), self.shop)
            self.assertIn('370 ⭐', screen.await_args.args[1])
            self.assertIn('900 ₽', screen.await_args.args[1])

        stars_order = await self.shop.create_order(101, 1, 'stars')
        rub_order = await self.shop.create_order(101, 1, 'cryptopay')
        self.assertEqual((stars_order['amount_stars'], rub_order['amount_rub']), (370, 900))

    async def test_greetings_panel_hides_product_channels_and_paginates_cleanly(self):
        _, purchase = await self.paid()
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111, -100112\n-100113' WHERE id=1")
        await self.db.execute(
            'INSERT INTO grants(purchase_id,user_id,chat_id) VALUES(?,?,?)',
            (purchase['id'], 101, -100114),
        )
        await self.db.execute(
            "INSERT INTO product_channel_links(chat_id,url) VALUES(-100115,'https://t.me/+p115')",
        )
        await self.db.execute(
            """INSERT INTO orders(id,user_id,title,amount_rub,amount_stars,duration_days,channels,provider,status,created_at,expires_at)
               VALUES('ord-116',101,'Paid Ch',100,50,30,'[-100116]','stars','paid',?,?)""",
            (now(), in_seconds(3600)),
        )
        await self.db.register(501, 'partner_501', 'Partner')
        await self.db.execute(
            "INSERT INTO partners(user_id,project_name,share_pct,created_at) VALUES(501,'Partner Project',50,?)",
            (now(),),
        )

        paid_rows = [
            (-100111, 'A Paid Tariff 1', 1, 1, 0, None),
            (-100112, 'B Paid Tariff 2', 1, 1, 0, None),
            (-100113, 'C Paid Tariff 3', 1, 1, 0, None),
            (-100114, 'D Paid Grant', 1, 1, 0, None),
            (-100115, 'E Paid Link', 1, 1, 0, None),
            (-100116, 'F Paid Order', 1, 1, 0, None),
            (-100199, 'G Partner Channel', 1, 1, 0, 501),
        ]
        funnel_rows = [
            (-100200 - idx, f'F{idx:02d} Funnel Channel', 1, 1, idx % 2, None)
            for idx in range(10)
        ]
        for chat_id, title, is_admin, can_invite, enabled, partner_id in paid_rows + funnel_rows:
            await self.db.execute(
                """INSERT INTO welcome_channels(chat_id,title,is_admin,can_invite,enabled,partner_id)
                   VALUES(?,?,?,?,?,?)""",
                (chat_id, title, is_admin, can_invite, enabled, partner_id),
            )

        with patch.object(admin, 'screen', new_callable=AsyncMock) as screen:
            await admin.greetings_menu(self.call('adm:greetings'), self.db, self.state)
            page0_text = screen.await_args.args[1]
            page0_buttons = [b for row in screen.await_args.kwargs['reply_markup'].inline_keyboard for b in row]
            page0_callbacks = [b.callback_data for b in page0_buttons]

            await admin.greetings_menu(self.call('adm:greetings:1'), self.db, self.state)
            page1_buttons = [b for row in screen.await_args.kwargs['reply_markup'].inline_keyboard for b in row]
            page1_callbacks = [b.callback_data for b in page1_buttons]

        self.assertNotIn('Платные каналы отмечены', page0_text)
        self.assertFalse(any('🔒' in b.text for b in page0_buttons + page1_buttons))

        page0_channels = [c for c in page0_callbacks if c.startswith('adm:greet:')]
        page1_channels = [c for c in page1_callbacks if c.startswith('adm:greet:')]
        self.assertEqual(len(page0_channels), 8)
        self.assertEqual(len(page1_channels), 2)
        self.assertEqual(set(page0_channels + page1_channels), {f'adm:greet:{-100200 - idx}' for idx in range(10)})
        for hidden_id in (-100111, -100112, -100113, -100114, -100115, -100116, -100199):
            self.assertNotIn(f'adm:greet:{hidden_id}', page0_callbacks)
            self.assertNotIn(f'adm:greet:{hidden_id}', page1_callbacks)

        self.assertIn('adm:greetings:1', page0_callbacks)
        self.assertNotIn('adm:greetings:0', page0_callbacks)
        self.assertIn('adm:greetings:0', page1_callbacks)
        self.assertNotIn('adm:greetings:2', page1_callbacks)

        # Hidden product channels must still automatically greet non-paying join applicants.
        from datetime import datetime, timezone
        from aurora_bot.greetings import greet_request

        await self.db.set_setting('greeting_enabled', '1')
        bot = NS(
            id=123,
            me=AsyncMock(return_value=NS(username='test_bot')),
            send_message=AsyncMock(),
            send_photo=AsyncMock(),
            send_video=AsyncMock(),
        )
        req = NS(
            chat=NS(id=-100111, type='channel', title='A Paid Tariff 1'),
            from_user=NS(id=302, is_bot=False, full_name='Bob'),
            user_chat_id=302,
            date=datetime.now(timezone.utc),
            invite_link=None,
            decline=AsyncMock(),
            approve=AsyncMock(),
        )
        outcome = await self.access.on_join_request(
            req,
            greet=lambda: greet_request(bot, self.db, req, paid_channel=True, update_id=9001),
        )
        self.assertEqual(outcome, 'denied')
        bot.send_message.assert_awaited_once()
        self.assertIn('выдаётся после оплаты', bot.send_message.await_args.args[1])
        req.decline.assert_awaited_once()

    async def test_purchase_alerts_setting_toggle_and_immediate_manual_approval_notice(self):
        with patch.object(admin, 'screen', new_callable=AsyncMock) as scr:
            await admin.settings(self.call('adm:settings'), self.db)
            self.assertIn('Уведомления о покупках · <b>включены</b>', scr.await_args.args[1])
            rm = scr.await_args.kwargs['rich_markup']
            self.assertLessEqual(len(rm.inline_keyboard), 10)
            cbs = [b.callback_data for row in rm.inline_keyboard for b in row]
            self.assertIn('adm:purchase_alerts:0', cbs)

            await admin.settings(self.call('adm:purchase_alerts:0'), self.db)
            self.assertEqual((await self.db.setting('purchase_alerts_enabled'))['value'], '0')
            self.assertIn('Уведомления о покупках · <b>выключены</b>', scr.await_args.args[1])

            await admin.settings(self.call('adm:purchase_alerts:1'), self.db)
            self.assertEqual((await self.db.setting('purchase_alerts_enabled'))['value'], '1')
            self.assertIn('Уведомления о покупках · <b>включены</b>', scr.await_args.args[1])

        cfg = Config('123:mock', frozenset({99}))
        manual_order = await self.shop.create_order(101, 1, 'manual')
        await self.shop.manual_review(manual_order['id'], 101)
        bot = NS(send_message=AsyncMock())
        with patch.object(admin, 'order_details', new_callable=AsyncMock):
            await admin.approve_manual(
                self.call(f"adm:approve:{manual_order['id']}"),
                self.shop, self.db, bot=bot, config=cfg,
            )
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.await_args.args[0], 99)
        self.assertIn('НОВАЯ ПОКУПКА', bot.send_message.await_args.args[1])
        self.assertIn('Ручной перевод', bot.send_message.await_args.args[1])


if __name__ == '__main__':
    unittest.main()
