import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from aurora_bot.access import AccessManager
from aurora_bot.config import Config
from aurora_bot.db import Database, in_seconds
from aurora_bot.handlers_admin import resume_manual_broadcast, save_link_correction, send_support_reply
from aurora_bot.handlers_user import access_card, my_accesses, submit_payment_support
from aurora_bot.service import Shop, ShopError, parse_date


class LaunchAccessTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = self.enterContext(TemporaryDirectory())
        self.db = Database(str(Path(self.temp) / 'test.sqlite3'))
        await self.db.init()
        self.shop = Shop(self.db)
        self.access = AccessManager(self.db, self.shop)
        await self.db.register(101, 'alice', 'Alice')
        await self.db.execute("UPDATE tariffs SET channel_ids='-1001', duration_days=365 WHERE id=1")

    async def buy(self, charge):
        order = await self.shop.create_order(101, 1, 'stars')
        self.assertTrue(await self.shop.authorize_stars(order['id'], 101, order['amount_stars'], charge))
        await self.shop.settle_stars(order['id'], 101, order['amount_stars'], charge)
        return order

    async def test_renewal_uses_current_price_and_adds_current_term(self):
        original = await self.buy('first')
        await self.db.execute("UPDATE tariffs SET duration_days=7,rub=800,stars=400 WHERE id=1")
        with self.assertRaisesRegex(ShopError, 'уже приобрели'):
            await self.shop.create_order(101, 1, 'stars')
        deadline = in_seconds(3500)
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE order_id=?', (deadline, original['id']))
        renewed = await self.buy('renewed')
        self.assertEqual((renewed['amount_stars'], renewed['duration_days']), (400, 7))
        purchases = await self.shop.purchases(101)
        self.assertEqual((parse_date(purchases[0]['expires_at']) - parse_date(deadline)).days, 7)
        with self.assertRaisesRegex(ShopError, 'уже приобрели'):
            await self.shop.create_order(101, 1, 'cryptopay')

    async def test_stars_renewal_compares_only_the_stars_price(self):
        original = await self.buy('first')
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE order_id=?', (in_seconds(3500), original['id']))
        renewal = await self.shop.create_order(101, 1, 'stars')
        await self.db.execute('UPDATE tariffs SET rub=9000, stars=270 WHERE id=1')
        self.assertFalse(await self.shop.authorize_stars(renewal['id'], 101, renewal['amount_stars'], 'old-stars'))

        renewal = await self.shop.create_order(101, 1, 'stars')
        await self.db.execute('UPDATE tariffs SET rub=1 WHERE id=1')
        self.assertTrue(await self.shop.authorize_stars(renewal['id'], 101, 270, 'new-rubles'))

    async def test_lifetime_purchase_blocks_new_order_but_remains_accessible(self):
        await self.db.execute('UPDATE tariffs SET duration_days=0 WHERE id=1')
        await self.buy('lifetime')
        with self.assertRaisesRegex(ShopError, 'уже приобрели'):
            await self.shop.create_order(101, 1, 'stars')
        target = NS(data='accesses', message=NS(answer=AsyncMock()), from_user=NS(id=101), answer=AsyncMock())
        await my_accesses(target, self.shop)
        target.message.answer.assert_awaited_once()
        button = target.message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
        self.assertTrue(button.callback_data.startswith('access_card:'))
        target.data = button.callback_data
        target.from_user.id = 202
        await access_card(target, self.shop)
        self.assertTrue(target.answer.await_args.kwargs['show_alert'])

    async def test_last_hour_and_expiry_messages_are_sent_once(self):
        order = await self.buy('timed')
        bot = NS(send_message=AsyncMock(), get_chat_member=AsyncMock(return_value=NS(status='member')),
                 ban_chat_member=AsyncMock())
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE order_id=?', (in_seconds(3590), order['id']))
        await self.access.notify_expiry(bot, before=True)
        await self.access.notify_expiry(bot, before=True)
        bot.send_message.assert_awaited_once()
        self.assertIn('в течение часа', bot.send_message.await_args.args[1])
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE order_id=?', (in_seconds(-1), order['id']))
        await self.access.revoke_expired(bot)
        await self.access.notify_expiry(bot, before=False)
        await self.access.notify_expiry(bot, before=False)
        bot.ban_chat_member.assert_awaited_once()
        self.assertEqual(bot.send_message.await_count, 2)
        self.assertIn('Срок доступа закончился', bot.send_message.await_args.args[1])

    async def test_expiry_rechecks_access_during_membership_lookup(self):
        order = await self.buy('first')
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE order_id=?', (in_seconds(-1), order['id']))
        started = asyncio.Event()
        continue_lookup = asyncio.Event()

        async def lookup(*args):
            started.set()
            await continue_lookup.wait()
            return NS(status='member')

        bot = NS(get_chat_member=lookup, ban_chat_member=AsyncMock())
        revoke = asyncio.create_task(self.access.revoke_expired(bot))
        await asyncio.wait_for(started.wait(), 2)
        await self.buy('new')
        continue_lookup.set()
        await revoke
        bot.ban_chat_member.assert_not_awaited()

    async def test_promo_cannot_silently_reuse_older_in_progress_price(self):
        order = await self.shop.create_order(101, 1, 'stars')
        await self.shop.authorize_stars(order['id'], 101, order['amount_stars'], 'in-progress')
        await self.db.execute("INSERT INTO promos(code,discount,max_uses) VALUES('DISCOUNT',10,1)")
        await self.shop.activate_promo(101, 'DISCOUNT')
        with self.assertRaisesRegex(ShopError, 'счёт в обработке'):
            await self.shop.create_order(101, 1, 'stars')
        await self.shop.release_stars_checkout(order['id'], 'in-progress')
        changed = await self.shop.create_order(101, 1, 'stars')
        self.assertEqual(changed['promo_code'], 'DISCOUNT')
        self.assertLess(changed['amount_stars'], order['amount_stars'])

    async def test_wrong_channel_report_and_correction_leave_shared_link_intact(self):
        await self.db.execute("UPDATE tariffs SET channel_ids='-1002' WHERE id=2")
        await self.db.execute("INSERT INTO product_channel_links(chat_id,url) VALUES(-1001,'https://t.me/+Old')")
        await self.buy('paid')
        bot = NS(send_message=AsyncMock())
        request = NS(chat=NS(id=-1002, title='Other'), from_user=NS(id=101,full_name='Alice'),
                     invite_link=NS(invite_link='https://t.me/+Old'), decline=AsyncMock())
        self.assertEqual(await self.access.on_join_request(request), 'denied')
        await self.access.report_wrong_channel(bot, request, [99], approved=False)
        await self.access.report_wrong_channel(bot, request, [99], approved=False)
        bot.send_message.assert_awaited_once()
        report = await self.db.read('SELECT id FROM access_link_reports')
        msg = NS(text='https://t.me/+Correct', from_user=NS(id=99), answer=AsyncMock())
        state = NS(get_data=AsyncMock(return_value={'report_id': report['id']}), clear=AsyncMock())
        await save_link_correction(msg, state, self.db, self.shop, bot)
        purchase = (await self.shop.purchases(101))[0]
        self.assertEqual((await self.shop.purchase_grants(purchase['id']))[0]['shared_url'], 'https://t.me/+Correct')
        self.assertEqual((await self.db.read('SELECT url FROM product_channel_links'))['url'], 'https://t.me/+Old')
        self.assertEqual(bot.send_message.await_args.args[0], 101)

    async def test_replacement_repairs_older_purchases_after_catalog_was_changed(self):
        old = 'https://t.me/+Old'
        await self.db.execute("UPDATE tariffs SET channel_ids='',duration_days=0,delivery_urls=? WHERE id=1",
                              (json.dumps([old]),))
        order = await self.buy('legacy-link')
        await self.db.execute("UPDATE tariffs SET channel_ids='-1001,-1002',delivery_urls='[]' WHERE id=1")
        await self.db.register(202)
        fresh = await self.shop.create_order(202, 1, 'stars')
        tariff = await self.shop.get_tariff(1)
        active, pending = await self.shop.replace_tariff_delivery(
            tariff, -1002, shared_url='https://t.me/+Verified', actor=99)
        self.assertEqual((active, pending), (1, 1))
        self.assertEqual((await self.shop.order(order['id']))['delivery_urls'], '[]')
        self.assertEqual((await self.shop.order(fresh['id']))['channels'], '[-1002]')
        access = (await self.shop.purchases(101))[0]
        self.assertIsNone(access['expires_at'])
        self.assertEqual((await self.shop.purchase_grants(access['id']))[0]['chat_id'], -1002)
        moved = await self.access.moved_purchase_for_request(NS(chat=NS(id=-1001), from_user=NS(id=101)))
        self.assertEqual(moved['id'], access['id'])
        with self.assertRaisesRegex(ShopError, 'уже изменилась'):
            await self.shop.replace_tariff_delivery(tariff, -1002, shared_url='https://t.me/+Other', actor=99)

    async def test_replacement_clears_all_old_links_and_preserves_a_refunded_order(self):
        old, other, new = ('https://t.me/+One', 'https://t.me/+Two', 'https://t.me/+Updated')
        await self.db.execute("UPDATE tariffs SET channel_ids='',duration_days=0,delivery_urls=? WHERE id=1",
                              (json.dumps([old, other]),))
        refunded = await self.buy('old-link-refunded')
        await self.shop.refund_stars('old-link-refunded', refunded['amount_stars'], user_id=101)
        paid = await self.buy('old-link-active')
        tariff = await self.shop.get_tariff(1)
        result = await self.shop.replace_tariff_delivery(tariff, -1002, shared_url=new, actor=99)
        self.assertEqual(result, (1, 0))
        self.assertEqual((await self.shop.order(paid['id']))['delivery_urls'], '[]')
        self.assertEqual(json.loads((await self.shop.order(refunded['id']))['delivery_urls']), [old, other])
        self.assertEqual((await self.shop.get_tariff(1))['channel_ids'], '-1002')

    async def test_support_stores_plain_text_and_reply_reaches_owner(self):
        bot = NS(send_message=AsyncMock())
        body = "<b>проверка</b> '; DROP TABLE orders; --"
        user_msg = NS(text=body, from_user=NS(id=101, username='alice', full_name='Alice'), answer=AsyncMock())
        state = NS(clear=AsyncMock())
        await submit_payment_support(user_msg, self.db, Config('123:mock', frozenset({99})), bot, state)
        ticket = await self.db.read('SELECT * FROM payment_support_tickets')
        self.assertEqual(ticket['body'], body)
        self.assertEqual(bot.send_message.await_args.args[0], 99)
        self.assertIsNone(bot.send_message.await_args.kwargs['parse_mode'])
        self.assertIn(body, bot.send_message.await_args.args[1])
        self.assertEqual((await self.db.read('SELECT count(*) AS n FROM orders'))['n'], 0)
        state.get_data = AsyncMock(return_value={'ticket_id': ticket['id']})
        await send_support_reply(NS(text='Ответ', answer=AsyncMock()), state, self.db, bot)
        self.assertEqual(bot.send_message.await_args.args[0], 101)

    async def test_broadcast_resume_only_sends_pending(self):
        await self.db.execute("INSERT INTO broadcast_jobs VALUES(1,99,99,'[55]',777,'all','running')")
        for user_id, status in ((101, 'sent'), (202, 'sending'), (303, 'pending')):
            await self.db.execute('INSERT INTO broadcast_recipients VALUES(1,?,?)', (user_id, status))
        bot = NS(copy_message=AsyncMock(return_value=NS(message_id=555)), edit_message_text=AsyncMock())
        await (await resume_manual_broadcast(bot, self.db))
        bot.copy_message.assert_awaited_once_with(303, 99, 55, protect_content=True)
        row = await self.db.read('SELECT state FROM broadcast_recipients WHERE user_id=202')
        self.assertEqual(row['state'], 'unknown')
