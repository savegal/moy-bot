from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aurora_bot.analytics import (
    acquisition_summary, attribute_campaign_order, campaign_click, campaign_delivered, campaign_summary,
    checkout_summary, payment_breakdown, payment_methods_funnel, prepare_campaign, product_sales,
    record_invoice_failure, record_screen_view, screen_views_summary,
)
from aurora_bot.db import Database, in_seconds, now
from aurora_bot.handlers_admin import (
    greeting_channel_card, owner_traffic_screen, products_report, sales_summary, stats,
)
from aurora_bot.owner_reports import order_issue_counts, order_issues, owner_sales_funnel, traffic_revenue
from aurora_bot.service import Shop
from aurora_bot.ui import cb, kb


class AnalyticsReportsTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.db = Database(str(Path(directory) / 'reports.sqlite3'))
        await self.db.init()
        self.shop = Shop(self.db)
        await self.db.execute("UPDATE tariffs SET channel_ids='-100199' WHERE id IN (1,2)")
        await self.db.execute("UPDATE tariffs SET active=0 WHERE id NOT IN (1,2,3)")

    async def test_owner_compares_paid_requests_and_net_bot_income_for_selected_period(self):
        await self.db.register(101)
        await self.db.register(202)
        await self.db.execute("INSERT INTO partners(user_id,project_name,share_pct,created_at) VALUES(202,'Partner',80,?)",
                              (now(),))
        await self.db.set_setting('partner_star_usd', '0.015')
        await self.db.set_setting('partner_usd_rub', '100')
        requested_at = int(time())
        events = [
            ('owner-a', -1001, 101, requested_at - 20, None),
            ('owner-b', -1001, 101, requested_at - 10, None),
            ('owner-c', -1001, 303, requested_at - 15, None),
            ('partner-before-detach', -1001, 202, requested_at - 30, 202),
            ('paid-channel', -100199, 101, requested_at - 5, None),
            ('old-dup', -1001, 1000, requested_at - 50 * 86400 - 99, None),
            *[(f'old-{index}', -1001, 1000 + index, requested_at - 50 * 86400 - index, None) for index in range(6)],
        ]
        for row in events:
            await self.db.execute('''INSERT INTO greeting_events(id,chat_id,user_id,requested_at,partner_id)
                VALUES(?,?,?,?,?)''', row)
        for provider, status, partner_id, net_rub in (
            ('manual', 'paid', None, 12.25),
            ('stars', 'paid', None, 0),
            ('manual', 'paid', 202, 500),
            ('manual', 'refunded', None, 1000),
            ('admin', 'paid', None, 1000),
        ):
            order = await self.shop.create_order(101, 1, provider)
            await self.db.execute('''UPDATE orders SET status=?, paid_at=?, partner_id=?, net_rub=?, amount_stars=5
                WHERE id=?''', (status, now(), partner_id, net_rub, order['id']))

        with patch('aurora_bot.handlers_admin.screen', new_callable=AsyncMock) as screen:
            for source, period, requests, alternative, delta in (
                ('all', '7', 2, 6, '+13.75'), ('owner', 'all', 8, 24, '−4.25'),
            ):
                with self.subTest(source=source, period=period):
                    call = SimpleNamespace(data=f'adm:stats:{period}:{source}', answer=AsyncMock())
                    await stats(call, self.db, self.shop)
                    text = screen.await_args.args[1]
                    rich = screen.await_args.kwargs['rich_html']
                    for body in (text, rich):
                        self.assertIn('Бот или Юра · мой трафик', body)
                        self.assertIn(f'{requests} × 3 ₽', body)
                        self.assertIn(f'<b>{alternative} ₽</b>', body)
                        self.assertIn('<b>≈ 19.75 ₽</b>', body)
                        self.assertIn(f'<b>{delta} ₽</b>', body)

            await stats(SimpleNamespace(data='adm:stats:7:partner', answer=AsyncMock()), self.db, self.shop)
            self.assertNotIn('Бот или Юра', screen.await_args.args[1])
            self.assertNotIn('Бот или Юра', screen.await_args.kwargs['rich_html'])

            for period, unique_req, total_events, external_rub, delta in (
                ('7', 2, 3, '6 ₽', '−6 ₽'),
                ('all', 8, 10, '24 ₽', '−24 ₽'),
            ):
                with self.subTest(traffic_period=period):
                    await owner_traffic_screen(
                        SimpleNamespace(data=f'adm:traffic:{period}:0:-:0', answer=AsyncMock()),
                        self.db,
                    )
                    rich = screen.await_args.kwargs['rich_html']
                    text = screen.await_args.args[1]
                    for body in (text, rich):
                        self.assertIn(f'<b>{unique_req} / {total_events}</b>', body)
                        self.assertIn(f'<b>{external_rub}</b>', body)
                        self.assertIn(f'<b>{delta}</b>', body)
                        self.assertIn(f'{delta} к Юре', body)
                    self.assertIn('Заявки (уникальные / событий)', rich)
                    self.assertIn('Юра · за уникальных', rich)

    async def test_sales_funnel_requires_a_matching_card_invoice_and_payment(self):
        requested = int(time()) - 3600
        for uid, suffix in ((101, 'a'), (202, 'b')):
            await self.db.register(uid, via_start=True)
            await self.db.execute('''INSERT INTO greeting_events
                (id,chat_id,user_id,requested_at,bot_started_at,invite_source,invite_label,is_paid_entry)
                VALUES(?, -1001, ?, ?, ?, ?, ?, 0)''', (suffix, uid, requested, in_seconds(-3000), suffix * 24, suffix))
            with patch('aurora_bot.analytics.now', return_value=in_seconds(-2700)):
                await record_screen_view(self.db, uid, 'tariff', 1)
            order = await self.shop.create_order(uid, 1 if uid == 101 else 2, 'stars')
            await self.db.execute('''UPDATE orders SET created_at=?,invoice_shown_at=?,paid_at=?,notice_sent_at=?,
                status='paid',net_rub=0,amount_stars=10 WHERE id=?''',
                (in_seconds(-2400), in_seconds(-2000), in_seconds(-1000), in_seconds(-900), order['id']))
        await self.db.execute('''INSERT INTO greeting_events(id,chat_id,user_id,requested_at,is_paid_entry)
            VALUES('delivery', -1001, 303, ?, 1), ('repeat', -1001, 101, ?, 0)''', (requested, requested + 1))
        self.assertEqual(await owner_sales_funnel(self.db, 7), {
            'requests': 3, 'applicants': 2, 'started': 2, 'cards': 2, 'invoices': 1, 'paid': 1, 'delivered': 1,
        })
        links = {row['source']: row for row in await traffic_revenue(self.db, 7, chat_id=-1001, groups=True, limit=10)}
        self.assertEqual({key: row['orders'] for key, row in links.items()}, {'a' * 24: 1, 'b' * 24: 1, 'unknown': 0})
        self.assertEqual(links['a' * 24]['title'], 'a')
        # Search by exact token always keeps the channel and source dimensions together.
        [other_channel] = await traffic_revenue(self.db, 7, chat_id=-1002, invite_source='a' * 24)
        self.assertEqual(other_channel['requests'], 0)

    async def test_period_counts_real_views_and_queue_uses_recorded_failures(self):
        await self.db.register(101)
        await self.db.register(202)
        with patch('aurora_bot.analytics.now', return_value=in_seconds(-15 * 86400)):
            await record_screen_view(self.db, 101, 'catalog')
        await record_screen_view(self.db, 101, 'catalog')
        self.assertEqual((await screen_views_summary(self.db, 7))['screens']['catalog'], {'users': 1, 'views': 1})
        self.assertEqual((await screen_views_summary(self.db, None))['screens']['catalog']['views'], 2)

        rejected = await self.shop.create_order(101, 1, '2328')
        in_progress = await self.shop.create_order(202, 1, '2328')
        await self.db.execute('UPDATE orders SET invoice_sending_at=? WHERE id=?', (now(), in_progress['id']))
        await record_invoice_failure(self.db, rejected['id'], 'rejected')
        self.assertEqual((await order_issue_counts(self.db))['invoice'], 1)
        self.assertEqual([row['id'] for row in await order_issues(self.db, 'invoice', 5, 0)], [rejected['id']])
        [bank] = (await payment_methods_funnel(self.db, 1))['external']
        self.assertEqual((bank['clicked_users'], bank['failed_creation_users']), (2, 1))
        await record_invoice_failure(self.db, rejected['id'], 'uncertain')
        self.assertEqual(await order_issue_counts(self.db), {'invoice': 0, 'reconcile': 1, 'delivery': 0})
        [bank] = (await payment_methods_funnel(self.db, 1))['external']
        self.assertEqual(bank['failed_creation_users'], 1)

    async def test_all_time_and_channel_purchases_with_repeated_requests(self):
        old = datetime.now(timezone.utc) - timedelta(days=50)
        timestamp = old.isoformat(timespec='seconds')
        for user_id in (101, 202):
            await self.db.register(user_id, via_start=True)
            await self.db.execute('UPDATE users SET first_start_at=?,created_at=? WHERE user_id=?',
                                  (timestamp, timestamp, user_id))

        requests = [('a1', -1001, 101, int(old.timestamp()) - 30),
                    ('a2', -1001, 101, int(old.timestamp()) - 20),
                    ('b1', -1002, 202, int(old.timestamp()) - 10)]
        for event_id, channel_id, user_id, requested_at in requests:
            await self.db.execute("""INSERT INTO greeting_events
                (id,chat_id,user_id,requested_at,sent_at,bot_started_at) VALUES(?,?,?,?,?,?)""",
                (event_id, channel_id, user_id, requested_at, timestamp, timestamp))
        for user_id, tariff_id, event_id in ((101, 1, 'a2'), (101, 2, 'a1'), (202, 1, 'b1')):
            order = await self.shop.create_order(user_id, tariff_id, 'stars')
            await self.db.execute('UPDATE orders SET greeting_event_id=?,created_at=? WHERE id=?',
                                  (event_id, timestamp, order['id']))
            await self.shop.settle_stars(order['id'], user_id, order['amount_stars'], event_id, paid_at=old)
        admin_grant = await self.shop.create_order(101, 1, 'admin')
        await self.db.execute("UPDATE orders SET greeting_event_id='a2' WHERE id=?", (admin_grant['id'],))
        await self.shop.settle(admin_grant['id'], 'admin')
        await self.db.execute('UPDATE tariffs SET active=0 WHERE id=2')

        self.assertEqual(await acquisition_summary(self.db, None, -1001), {
            'requests': 2, 'applicants': 1, 'delivered': 1, 'started': 1, 'issued': 1, 'buyers': 1,
            'first_buyers': 1, 'repeat_buyers': 1, 'repeat_payments': 1,
        })
        rows = await product_sales(self.db, None, 10, 0, chat_id=-1001)
        self.assertEqual({row['id']: row['sales'] for row in rows}, {1: 1, 2: 1, 3: 0})
        self.assertEqual({row['id']: row['sales'] for row in await product_sales(self.db, 30, 10, 0, chat_id=-1001)},
                         {1: 0, 3: 0})
        self.assertEqual((await sales_summary(self.db, None))['paid'], 3)
        self.assertEqual((await sales_summary(self.db, 30))['paid'], 0)
        self.assertEqual((await checkout_summary(self.db, None))['bought'], 2)
        self.assertEqual(sum(row['payments'] for row in await payment_breakdown(self.db, None)), 3)

        call = SimpleNamespace(data='adm:stats:all', answer=AsyncMock())
        with patch('aurora_bot.handlers_admin.screen', new_callable=AsyncMock) as screen:
            await stats(call, self.db, self.shop)
            self.assertIn('Всё время', screen.await_args.args[1])
            self.assertIn('adm:products:all:0', str(screen.await_args.kwargs['reply_markup']))
            channel = dict(chat_id=-1001, title='Первый канал', is_admin=1, can_invite=1, enabled=1, auto_approve=0)
            await greeting_channel_card(call, self.db, channel)
            self.assertIn('Получили приветствие · <b>1</b>', screen.await_args.args[1])
            self.assertEqual(screen.await_args.args[1].count('<b>1</b> оплачено'), 2)
            self.assertIn('<b>0</b> оплачено', screen.await_args.args[1])
            self.assertIn('adm:products:all:-1001:0', str(screen.await_args.kwargs['reply_markup']))
            call.data = 'adm:products:all:-1001:0'
            await products_report(call, self.db)
            self.assertIn('adm:funnel:all:-1001', str(screen.await_args.kwargs['reply_markup']))
            self.assertEqual(screen.await_args.args[1].count('Заказов 1'), 2)

    async def test_campaign_attribution_freezes_when_invoice_is_issued(self):
        await self.db.register(101)
        await self.db.register(202)
        buttons = kb((cb('Открыть', 'tariff:1'),))
        first, _ = await prepare_campaign(self.db, 101, 'cart', buttons)
        await campaign_click(self.db, 101, first)
        await campaign_delivered(self.db, first)
        original = await self.shop.create_order(101, 1, 'stars')
        await attribute_campaign_order(self.db, original['id'])
        await self.db.execute('UPDATE orders SET invoice_sent_at=? WHERE id=?', (now(), original['id']))
        later, _ = await prepare_campaign(self.db, 101, 'promo', buttons)
        await campaign_delivered(self.db, later)
        await campaign_click(self.db, 101, later)
        await attribute_campaign_order(self.db, original['id'])
        self.assertTrue(await self.shop.settle_stars(original['id'], 101, original['amount_stars'], 'original'))

        unrelated = await self.shop.create_order(202, 2, 'stars')
        await self.db.execute('INSERT INTO campaign_orders(order_id,touch_id,clicked_at) VALUES(?,?,?)',
                              (unrelated['id'], first, now()))
        self.assertTrue(await self.shop.settle_stars(unrelated['id'], 202, unrelated['amount_stars'], 'unrelated'))

        reports = {row['campaign']: row for row in await campaign_summary(self.db, None)}
        self.assertEqual((reports['cart']['sent'], reports['cart']['clicked'], reports['cart']['orders']), (1, 1, 1))
        self.assertEqual((reports['promo']['clicked'], reports['promo']['orders']), (1, 0))

        late, _ = await prepare_campaign(self.db, 202, 'review', buttons)
        await self.db.execute('UPDATE campaign_touches SET sent_at=?, clicked_at=? WHERE id=?',
                              (in_seconds(-8 * 86400), now(), late))
        await self.db.execute('UPDATE campaign_orders SET touch_id=? WHERE order_id=?', (late, unrelated['id']))
        reports = {row['campaign']: row for row in await campaign_summary(self.db, None)}
        self.assertEqual((reports['review']['sent'], reports['review']['clicked'], reports['review']['orders']), (1, 0, 0))
