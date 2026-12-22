"""Regression tests for bot-block telemetry, audience health, and partnership math audit fixes."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aurora_bot.analytics import (
    audience_health_summary,
    cohort_behavior_summary,
    mark_permanent_delivery_block,
    owner_pnl_summary,
    partner_balance,
    partner_balance_con,
    partner_channels_list,
    partner_dashboard_stats,
    partner_product_sales,
    partners_report,
    payment_methods_funnel,
)
from aurora_bot.db import Database, in_seconds, now
from aurora_bot.handlers_admin import (
    audience_health_screen, campaign_report, cohort_behavior_screen, stats, user_card, user_list, views_payments_report,
)
from aurora_bot.handlers_admin_partners import _render_partner_card, partner_pnl_report_cb
from aurora_bot.handlers_partner import _payout_request_error, render_partner_home
from aurora_bot.handlers_user import private_chat_member_changed
from aurora_bot.service import Shop
from aurora_bot.ui import validate_section_html


def _call(user_id: int, data: str):
    return SimpleNamespace(
        from_user=SimpleNamespace(id=user_id, username=f'u{user_id}', full_name=f'User {user_id}'),
        data=data,
        answer=AsyncMock(),
        message=SimpleNamespace(chat=SimpleNamespace(id=user_id, type='private')),
    )


def _check_rich(tc: IsolatedAsyncioTestCase, rich_html: str, rich_markup=None):
    tc.assertNotIn('</table><table', rich_html)
    tc.assertNotIn('&lt;b&gt;', rich_html)
    if rich_markup is not None:
        tc.assertLessEqual(len(rich_markup.inline_keyboard), 10)
        for row in rich_markup.inline_keyboard:
            tc.assertLessEqual(len(row), 8)


class AnalyticsAndPartnershipAuditTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.db = Database(str(Path(directory) / 'audit.sqlite3'))
        await self.db.init()
        self.shop = Shop(self.db)
        self.shop.external_providers.update({'cactuspay', 'merchant001'})
        await self.db.execute("UPDATE tariffs SET channel_ids='-100199' WHERE id IN (1,2,3)")

    async def test_private_chat_member_block_unblock_and_audience_health(self):
        # Empty DB is zero-division safe.
        empty = await audience_health_summary(self.db, None)
        self.assertEqual((empty['total'], empty['reachable'], empty['blocked'], empty['abandoners_rub']), (0, 0, 0, 0))
        with patch('aurora_bot.handlers_admin.screen', new_callable=AsyncMock) as scr:
            await audience_health_screen(_call(99, 'adm:audience:all:all'), self.db)
            validate_section_html(scr.await_args.args[1])
            _check_rich(self, scr.await_args.kwargs['rich_html'], scr.await_args.kwargs.get('reply_markup'))

        # User 101: greeting arrival, blocks via my_chat_member (kicked), then unblocks (member).
        ts = int(time())
        await self.db.execute(
            "INSERT INTO greeting_events(id,chat_id,user_id,requested_at,sent_at,bot_started_at) VALUES('g101',-1001,101,?,?,?)",
            (ts - 60, in_seconds(-50), now()),
        )
        await self.db.register(101, 'u101', 'One', via_start=True)
        await private_chat_member_changed(
            SimpleNamespace(chat=SimpleNamespace(id=101, type='private'), new_chat_member=SimpleNamespace(status='kicked')),
            self.db,
        )
        u101 = await self.db.read('SELECT * FROM users WHERE user_id=101')
        self.assertTrue(u101['bot_blocked_at'])
        self.assertEqual(u101['bot_blocked_source'], 'my_chat_member')
        self.assertTrue(u101['promo_push_retry_at'].startswith('9999-'))

        # Unknown user kicking bot does not pollute users table.
        await private_chat_member_changed(
            SimpleNamespace(chat=SimpleNamespace(id=9999, type='private'), new_chat_member=SimpleNamespace(status='kicked')),
            self.db,
        )
        self.assertIsNone(await self.db.read('SELECT 1 FROM users WHERE user_id=9999'))

        # User 101 unblocks via my_chat_member -> clears block markers and sets bot_unblocked_at.
        await private_chat_member_changed(
            SimpleNamespace(chat=SimpleNamespace(id=101, type='private'), new_chat_member=SimpleNamespace(status='member')),
            self.db,
        )
        u101 = await self.db.read('SELECT * FROM users WHERE user_id=101')
        self.assertIsNone(u101['bot_blocked_at'])
        self.assertIsNone(u101['promo_push_retry_at'])
        self.assertTrue(u101['bot_unblocked_at'])

        # User 102: legacy 9999- push block (no bot_blocked_at).
        await self.db.register(102, 'u102', 'Two', via_start=True)
        await self.db.execute(
            "UPDATE users SET promo_push_retry_at='9999-12-31T23:59:59+00:00', review_push_retry_at='9999-12-31T23:59:59+00:00' WHERE user_id=102",
        )
        # User 103: blocked by broadcast_error.
        await self.db.register(103, 'u103', 'Three', via_start=True)
        await mark_permanent_delivery_block(self.db, 103, source='broadcast_error')
        # Telegram confirmation upgrades source cleanly.
        await self.db.register(104, 'u104', 'Four', via_start=True)
        await mark_permanent_delivery_block(self.db, 104, source='push_error')
        await private_chat_member_changed(
            SimpleNamespace(chat=SimpleNamespace(id=104, type='private'), new_chat_member=SimpleNamespace(status='kicked')),
            self.db,
        )

        # User 105: hot abandoner with expired Stars (480⭐ -> ~519 ₽) and CactusPay (1000 ₽ -> 860 ₽ net) -> max counted once!
        await self.db.register(105, 'u105', 'Five', via_start=True)
        o1 = await self.shop.create_order(105, 1, 'stars')
        o2 = await self.shop.create_order(105, 2, 'cactuspay')
        await self.db.execute("UPDATE orders SET status='expired', amount_rub=747, amount_stars=480 WHERE id=?", (o1['id'],))
        await self.db.execute("UPDATE orders SET status='expired', amount_rub=1000, net_rub=0 WHERE id=?", (o2['id'],))

        # User 106: buyer, reachable.
        await self.db.register(106, 'u106', 'Six', via_start=True)
        ob = await self.shop.create_order(106, 1, 'stars')
        await self.shop.settle_stars(ob['id'], 106, ob['amount_stars'], 'chg-106')

        health = await audience_health_summary(self.db, None)
        self.assertEqual(health['total'], 6)
        self.assertEqual(health['reachable'], 3)
        self.assertEqual(health['blocked'], 3)
        self.assertEqual(health['blocked_telegram'], 1)
        self.assertEqual(health['blocked_broadcast'], 1)
        self.assertEqual(health['blocked_push'], 1)
        self.assertEqual(health['unblocked_count'], 1)
        self.assertEqual(health['buyers'], 1)
        self.assertEqual(health['abandoners_reachable'], 1)
        self.assertEqual(health['abandoners_rub'], 860)
        self.assertEqual(health['greeting_total'], 1)
        self.assertEqual(health['greeting_blocked'], 0)
        self.assertEqual(health['direct_total'], 5)
        self.assertEqual(health['direct_blocked'], 3)

        # New user_list filters return exact matching users.
        with patch('aurora_bot.handlers_admin.screen', new_callable=AsyncMock) as scr:
            for mode, expected in (
                ('blocked', {'adm:user:102', 'adm:user:103', 'adm:user:104'}),
                ('alive', {'adm:user:101', 'adm:user:105', 'adm:user:106'}),
                ('abandoners', {'adm:user:105'}),
            ):
                await user_list(_call(99, f'adm:users:{mode}:0'), self.db)
                validate_section_html(scr.await_args.args[1])
                _check_rich(self, scr.await_args.kwargs['rich_html'], scr.await_args.kwargs['rich_markup'])
                got = {
                    b.callback_data
                    for row in scr.await_args.kwargs['reply_markup'].inline_keyboard
                    for b in row if b.callback_data and b.callback_data.startswith('adm:user:')
                }
                self.assertEqual(got, expected)

            # user_card shows blocked & unblocked status labels clearly.
            await user_card(_call(99, 'adm:user:104'), self.db)
            self.assertIn('🚫 Заблокировал бота', scr.await_args.args[1])
            await user_card(_call(99, 'adm:user:101'), self.db)
            self.assertIn('вернулся', scr.await_args.args[1])

    async def test_partnership_net_fallback_repeat_cr_overpayment_and_cactus_reconcile(self):
        pid = 2001
        await self.db.register(pid, 'prt', 'Partner One', via_start=True)
        await self.db.execute(
            "INSERT INTO partners(user_id,project_name,contact,share_pct,status,created_at) VALUES(?,?,?,80,'active',?)",
            (pid, 'Alpha', '@prt', now()),
        )
        ch_id = -100777888
        await self.db.execute(
            """INSERT INTO welcome_channels(chat_id,title,is_admin,can_invite,enabled,auto_approve,owner_type,partner_id)
               VALUES(?,?,1,1,1,0,'partner',?)""",
            (ch_id, 'Alpha Ch', pid),
        )
        await self.db.set_setting('partner_sbp_fee_pct', '10')
        await self.db.set_setting('partner_stars_hold_days', '21')
        await self.db.set_setting('partner_star_usd', '0.013')
        await self.db.set_setting('partner_usd_rub', '100')

        # 1 applicant places 2 paid orders -> old bug divided 2 / 1 = 200%!
        buyer = 3001
        await self.db.register(buyer, 'b3001', 'Buyer', via_start=True)
        req_ts = int(time()) - 120
        await self.db.execute(
            """INSERT INTO greeting_events(id,chat_id,user_id,requested_at,sent_at,bot_started_at,partner_id)
               VALUES('ev-a',?,?,?,?,?,?)""",
            (ch_id, buyer, req_ts, in_seconds(-110), in_seconds(-100), pid),
        )
        # Historic CactusPay order with net_rub=0 and cactus_fee_minor=NULL (must use net_revenue_sql fallback: 1000 * 0.9 = 900!).
        o_leg = await self.shop.create_order(buyer, 1, 'cactuspay')
        await self.db.execute(
            """UPDATE orders SET status='paid', paid_at=?, external_id='11111111-1111-4111-8111-111111111111',
               greeting_event_id='ev-a', partner_id=?, partner_share_pct=80,
               amount_rub=1000, net_rub=0, partner_rub=720, partner_available_at=?, cactus_fee_minor=NULL
               WHERE id=?""",
            (in_seconds(-60), pid, in_seconds(-60), o_leg['id']),
        )
        # Stars order in 21-day hold.
        o_st = await self.shop.create_order(buyer, 2, 'stars')
        await self.db.execute(
            """UPDATE orders SET status='paid', paid_at=?, greeting_event_id='ev-a',
               partner_id=?, partner_share_pct=80, amount_stars=100, partner_stars=80,
               partner_available_at=? WHERE id=?""",
            (in_seconds(-50), pid, in_seconds(21 * 86400), o_st['id']),
        )
        # Verify dashboard, products, report, and owner_pnl agree on net_rub == 900!
        pstats = await partner_dashboard_stats(self.db, pid, 7)
        pnl = await owner_pnl_summary(self.db, 7)
        [rep] = await partners_report(self.db, 7)
        prods = await partner_product_sales(self.db, pid, 7, 10, 0)
        self.assertEqual(pstats['rub_net'], 900.0)
        self.assertEqual(pnl['partners_net_rub'], 900.0)
        self.assertEqual(round(float(rep['net_rub']), 2), 900.0)
        self.assertEqual(round(sum(float(p['net_rub']) for p in prods), 2), 900.0)
        self.assertEqual((pstats['cohort_buyers'], pstats['orders'], pstats['repeat_orders'], pstats['cactus_pending']), (1, 2, 1, 1))

        # Channels list includes started + earnings.
        [ch_row] = await partner_channels_list(self.db, pid)
        self.assertEqual((ch_row['applicants'], ch_row['started'], ch_row['paid_orders']), (1, 1, 2))
        self.assertEqual((round(float(ch_row['partner_rub']), 2), int(ch_row['partner_stars'])), (720.0, 80))

        # Record real CactusPay credit (fee = 50 ₽ -> net = 950 ₽, partner = 760 ₽).
        notice = (
            'Успешная оплата\n'
            'Сумма: 1000 руб.\n'
            'Комиссия: 50 руб.\n'
            'Зачислено: 9.5 USD\n'
            '〰️ 11111111-1111-4111-8111-111111111111'
        )
        self.assertTrue(await self.shop.record_cactus_credit(o_leg['id'], notice, 99))
        pstats_after = await partner_dashboard_stats(self.db, pid, 7)
        self.assertEqual((pstats_after['rub_net'], pstats_after['partner_rub'], pstats_after['cactus_pending']), (950.0, 760.0, 0))

        # Balance hold + unlock date + overpayment after refund following payout.
        bal = await partner_balance(self.db, pid)
        self.assertEqual((bal['available_rub'], bal['hold_stars']), (760.0, 80))
        self.assertTrue(bal['next_unlock_at'])

        # Missing partner_min_payout_rub setting does not raise KeyError.
        self.assertIn('Минимальный порог', _payout_request_error({'open_request': None, 'available_rub': 0, 'available_stars': 0}, {}))

        # Simulate payout of 760 ₽ and then refund of the order -> overpayment (-760 ₽).
        await self.db.execute(
            "INSERT INTO partner_payouts(partner_id,amount_rub,amount_stars,usd_equivalent,method_note,admin_id,created_at) VALUES(?,760,0,7.6,'USDT',99,?)",
            (pid, now()),
        )
        await self.db.execute("UPDATE orders SET status='refunded' WHERE id=?", (o_leg['id'],))
        [rep_over] = await partners_report(self.db, 7)
        self.assertEqual(round(float(rep_over['due_rub']), 2), -760.0)
        self.assertEqual(int(rep_over['refunded_orders']), 1)

        # Render partner home, admin partner card, and admin partner report cleanly.
        with patch('aurora_bot.handlers_partner.send_section', new_callable=AsyncMock) as p_scr:
            await render_partner_home(_call(pid, 'prt:home:7'), self.db, '7')
            html_text = p_scr.await_args.args[1]['value']
            rich_html = p_scr.await_args.args[1]['rich_html']
            self.assertIn('Купили из заявок · <b>1 · 100,0%</b>', html_text)
            self.assertNotIn('200,0%', html_text)
            self.assertIn('Ближайшая разблокировка', html_text)
            self.assertIn('Возвраты за период', html_text)
            _check_rich(self, rich_html, p_scr.await_args.kwargs['rich_markup'])

        with patch('aurora_bot.handlers_admin_partners.screen', new_callable=AsyncMock) as a_scr:
            await _render_partner_card(_call(99, f'adm:prt:card:{pid}:7'), self.db, pid, '7')
            validate_section_html(a_scr.await_args.args[1])
            _check_rich(self, a_scr.await_args.kwargs['rich_html'], a_scr.await_args.kwargs['reply_markup'])
            await partner_pnl_report_cb(_call(99, 'adm:prt:report:7'), self.db)
            rep_text = a_scr.await_args.args[1]
            self.assertIn('Переплата', rep_text)
            self.assertIn('↺ ', str(a_scr.await_args.kwargs['reply_markup']))
            _check_rich(self, a_scr.await_args.kwargs['rich_html'], a_scr.await_args.kwargs['reply_markup'])

        # NULL partner_available_at and paid_at still count consistently in unlocked + hold == earned.
        with self.db.connect() as con:
            con.execute(
                """UPDATE orders SET status='paid', partner_available_at=NULL, paid_at=NULL, partner_stars=50
                   WHERE id=?""",
                (o_st['id'],),
            )
            bal_null = partner_balance_con(con, pid, now())
            self.assertEqual(bal_null['unlocked_stars'] + bal_null['hold_stars'], bal_null['earned_stars'])

    async def test_payment_methods_funnel_and_stats_screens_render_cleanly(self):
        await self.db.register(501, 'u501', 'FiveOhOne', via_start=True)
        o_exp = await self.shop.create_order(501, 1, 'stars')
        await self.db.execute(
            "UPDATE orders SET status='expired', checkout_shown_at=?, invoice_shown_at=? WHERE id=?",
            (now(), now(), o_exp['id']),
        )
        o_cac = await self.shop.create_order(501, 1, 'cactuspay')
        await self.db.execute(
            "UPDATE orders SET status='expired', external_id='ext-1', payment_url='https://pay.test/1' WHERE id=?",
            (o_cac['id'],),
        )
        pm = await payment_methods_funnel(self.db, 7)
        self.assertEqual(pm['stars']['invoice_shown_users'], 1)
        self.assertEqual((pm['stars']['abandoned_users'], pm['stars']['abandoned_orders']), (1, 1))
        [ext] = pm['external']
        self.assertEqual((ext['abandoned_users'], ext['abandoned_orders']), (1, 1))

        with patch('aurora_bot.handlers_admin.screen', new_callable=AsyncMock) as scr:
            for route, handler in (
                ('adm:stats:7:all', lambda c: stats(c, self.db, self.shop)),
                ('adm:views:pay:7:all', lambda c: views_payments_report(c, self.db)),
                ('adm:campaigns:7', lambda c: campaign_report(c, self.db)),
            ):
                await handler(_call(99, route))
                validate_section_html(scr.await_args.args[1].replace('P&L', 'P&amp;L'))
                _check_rich(self, scr.await_args.kwargs['rich_html'], scr.await_args.kwargs.get('rich_markup') or scr.await_args.kwargs['reply_markup'])

    async def test_real_prod_copy_migration_and_audience_metrics(self):
        src = Path(__file__).resolve().parents[2] / 'bot_server_copy.sqlite3'
        if not src.exists():
            self.skipTest('bot_server_copy.sqlite3 not present')
        with TemporaryDirectory() as td:
            dst = Path(td) / src.name
            for ext in ('', '-wal', '-shm'):
                p = Path(str(src) + ext)
                if p.exists():
                    (Path(td) / p.name).write_bytes(p.read_bytes())
            copy_db = Database(str(dst))
            await copy_db.init()
            with copy_db.connect() as con:
                self.assertEqual(con.execute('PRAGMA user_version').fetchone()[0], 35)
                self.assertEqual(con.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            health = await audience_health_summary(copy_db, None)
            self.assertEqual(health['total'], 776)
            self.assertEqual(health['blocked'], 598)
            self.assertEqual(health['reachable'], 178)
            self.assertEqual(health['buyers'], 5)
            self.assertEqual(health['buyers_blocked'], 0)
            self.assertEqual(health['abandoners_reachable'], 17)
            self.assertEqual(health['greeting_total'], 691)
            self.assertEqual(health['greeting_blocked'], 555)
            pm = await payment_methods_funnel(copy_db, None)
            self.assertEqual(pm['stars']['precheckout_users'], 4)
            self.assertGreater(pm['stars']['abandoned_orders'], 100)
            # Partner reports on real copy run cleanly with zero partners.
            self.assertEqual(await partners_report(copy_db, 30), [])

    async def test_cohort_behavior_summary_and_screen(self):
        # Empty DB is zero-division safe and renders valid HTML/Rich markup.
        empty = await cohort_behavior_summary(self.db, None)
        self.assertEqual(empty['total'], 0)
        self.assertEqual(empty['traffic_quality']['label'], '⏳ Мало данных')
        with patch('aurora_bot.handlers_admin.screen', new_callable=AsyncMock) as scr:
            await cohort_behavior_screen(_call(99, 'adm:behavior:all:all'), self.db)
            validate_section_html(scr.await_args.args[1])
            _check_rich(self, scr.await_args.kwargs['rich_html'], scr.await_args.kwargs['reply_markup'])

        # 1. Buyer (direct, premium, switched 2 providers -> paid in < 1m).
        await self.db.register(701, 'b701', 'Buyer', via_start=True)
        await self.db.execute('UPDATE users SET is_premium=1, first_start_at=?, last_seen=? WHERE user_id=701', (in_seconds(-120), in_seconds(-60)))
        await self.db.execute(
            "INSERT INTO screen_views(user_id,screen_key,tariff_id,first_viewed_at,last_viewed_at,views_count) VALUES(701,'preview',1,?,?,3)",
            (in_seconds(-110), in_seconds(-90)),
        )
        o_fail = await self.shop.create_order(701, 1, 'stars')
        await self.db.execute("UPDATE orders SET status='expired' WHERE id=?", (o_fail['id'],))
        o_ok = await self.shop.create_order(701, 1, 'cactuspay')
        await self.db.execute("UPDATE orders SET status='paid', paid_at=? WHERE id=?", (in_seconds(-80), o_ok['id']))

        # 2. Abandoner alive (direct, last screen checkout, 1 provider).
        await self.db.register(702, 'a702', 'Aband', via_start=True)
        await self.db.execute('UPDATE users SET first_start_at=?, last_seen=? WHERE user_id=702', (in_seconds(-600), in_seconds(-400)))
        await self.db.execute(
            "INSERT INTO screen_views(user_id,screen_key,tariff_id,first_viewed_at,last_viewed_at,views_count) VALUES(702,'checkout',1,?,?,2)",
            (in_seconds(-500), in_seconds(-400)),
        )
        o_ab = await self.shop.create_order(702, 1, 'stars')
        await self.db.execute("UPDATE orders SET status='expired' WHERE id=?", (o_ab['id'],))

        # 3. Stayer alive (last screen catalog, active 10m).
        await self.db.register(703, 's703', 'Stay', via_start=True)
        await self.db.execute('UPDATE users SET first_start_at=?, last_seen=? WHERE user_id=703', (in_seconds(-900), in_seconds(-300)))
        await self.db.execute(
            "INSERT INTO screen_views(user_id,screen_key,tariff_id,first_viewed_at,last_viewed_at,views_count) VALUES(703,'catalog',0,?,?,4)",
            (in_seconds(-850), in_seconds(-300)),
        )

        # 4. Blocked with exact bot_blocked_at in 1-5m bucket, last screen tariff.
        await self.db.register(704, 'x704', 'Blk', via_start=True)
        await self.db.execute(
            "UPDATE users SET first_start_at=?, last_seen=?, bot_blocked_at=?, bot_blocked_source='my_chat_member' WHERE user_id=704",
            (in_seconds(-600), in_seconds(-580), in_seconds(-480)),
        )
        await self.db.execute(
            "INSERT INTO screen_views(user_id,screen_key,tariff_id,first_viewed_at,last_viewed_at,views_count) VALUES(704,'tariff',2,?,?,1)",
            (in_seconds(-590), in_seconds(-580)),
        )

        data = await cohort_behavior_summary(self.db, None)
        self.assertEqual(data['total'], 4)
        self.assertEqual(data['segments']['buyer']['users'], 1)
        self.assertEqual(data['segments']['abandoner_alive']['users'], 1)
        self.assertEqual(data['segments']['stayer_alive']['users'], 1)
        self.assertEqual(data['segments']['blocked']['users'], 1)
        self.assertEqual(data['last_screen']['blocked'], [('tariff', 1)])
        self.assertEqual(data['last_screen']['stayer_alive'], [('catalog', 1)])
        self.assertEqual(data['buyer_time']['<1m'], 1)
        self.assertEqual(data['blocked_active']['<1m'], 1)
        self.assertEqual(data['blocked_exact']['1-5m'], 1)
        self.assertEqual(data['stayer_active']['5-30m'], 1)
        self.assertEqual(data['provider_switching'], {'single_users': 1, 'single_buyers': 0, 'multi_users': 1, 'multi_buyers': 1})

        with patch('aurora_bot.handlers_admin.screen', new_callable=AsyncMock) as scr:
            await cohort_behavior_screen(_call(99, 'adm:behavior:7:all'), self.db)
            text = scr.await_args.args[1]
            self.assertIn('Качество трафика', text)
            self.assertIn('Точный момент блокировки', text)
            self.assertIn('Переключались (2+ способа)', text)
            self.assertIn('до 1 мин.', text)
            validate_section_html(text)
            _check_rich(self, scr.await_args.kwargs['rich_html'], scr.await_args.kwargs['reply_markup'])

            await stats(_call(99, 'adm:stats:7:all'), self.db, self.shop)
            self.assertIn('adm:behavior:7:all', str(scr.await_args.kwargs['reply_markup']))
            await audience_health_screen(_call(99, 'adm:audience:7:all'), self.db)
            self.assertIn('adm:behavior:7:all', str(scr.await_args.kwargs['reply_markup']))
