"""Regression tests for deduped ops alerts, micro-offer duration guard, test flags, and price_displayed."""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import zipfile

from aurora_bot.alerts import check_sale_channels_health, fire_ops_alert, resolve_ops_alert
from aurora_bot.analytics import audience_health_summary, campaign_summary, checkout_summary, funnel_summary, payment_methods_funnel, product_sales, users_origin_summary
from aurora_bot.config import Config
from aurora_bot.db import Database, in_seconds, now
from aurora_bot.db_export import analysis_export
from aurora_bot.handlers_admin import sales_summary, toggle_order_test_flag, toggle_user_test_flag
from aurora_bot.handlers_user import process_stars_pre_checkout
from aurora_bot.journey import journey_summary
from aurora_bot.micro_offers import dispatch_micro_offers, micro_offer_duration_issue
from aurora_bot.owner_reports import owner_sales_funnel, traffic_revenue
from aurora_bot.product_analytics import catalog_position_report, cohort_horizon_report, record_catalog_impressions
from aurora_bot.service import Shop, ShopError
from aurora_bot.stars_analytics import cohort_unit_economics
from aurora_bot.workers import reconcile_external, reconcile_stars


def _cfg(admin_ids=(99,)) -> Config:
    return Config(
        token='123456:TESTTOKEN',
        admin_ids=tuple(admin_ids),
        db_path=':memory:',
        allow_external_methods=True,
    )


class _FakeBot:
    def __init__(self, fail_send=False):
        self.sent: list[tuple[int, str]] = []
        self.fail_send = fail_send

    async def send_message(self, chat_id: int, text: str, **kwargs):
        if self.fail_send:
            raise RuntimeError('telegram down')
        self.sent.append((chat_id, text))


class OpsAlertsAndFlagsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.db_path = f'{self.tmp.name}/test.sqlite3'
        self.db = Database(self.db_path)
        await self.db.init()
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111' WHERE id IN (1, 4)")
        self.shop = Shop(self.db)
        self.cfg = _cfg(admin_ids=(99, 100))

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_ops_alert_dedup_rollback_and_resolve(self):
        # Failed delivery does not suppress the next retry and preserves previous detail on rollback.
        broken_bot = _FakeBot(fail_send=True)
        self.assertFalse(await fire_ops_alert(broken_bot, self.db, self.cfg, 'channel:-1001', 'down'))
        self.assertIsNone(await self.db.read("SELECT * FROM ops_alerts WHERE alert_key='channel:-1001'"))

        # First real delivery sends once to each admin; repeat within cooldown is suppressed.
        bot = _FakeBot()
        self.assertTrue(await fire_ops_alert(bot, self.db, self.cfg, 'channel:-1001', 'down', cooldown_seconds=3600))
        self.assertEqual([c for c, _ in bot.sent], [99, 100])
        self.assertFalse(await fire_ops_alert(bot, self.db, self.cfg, 'channel:-1001', 'down again', cooldown_seconds=3600))
        self.assertEqual(len(bot.sent), 2)

        # After resolve, a failed retry rolls back cleanly and keeps previous detail.
        await resolve_ops_alert(self.db, 'channel:-1001')
        self.assertFalse(await fire_ops_alert(broken_bot, self.db, self.cfg, 'channel:-1001', 'down 2', cooldown_seconds=3600))
        row_after_rb = await self.db.read("SELECT detail, resolved_at FROM ops_alerts WHERE alert_key='channel:-1001'")
        self.assertEqual(row_after_rb['detail'], 'down')
        self.assertIsNotNone(row_after_rb['resolved_at'])

        # Subsequent real delivery notifies immediately even inside cooldown window.
        self.assertTrue(await fire_ops_alert(bot, self.db, self.cfg, 'channel:-1001', 'down 2', cooldown_seconds=3600))
        self.assertEqual(len(bot.sent), 4)

    async def test_check_sale_channels_health_alerts_once_and_resolves(self):
        await self.db.execute("UPDATE tariffs SET active=0")
        await self.db.execute("UPDATE tariffs SET active=1, channel_ids='-100555' WHERE id=1")
        bot = _FakeBot()
        with patch('aurora_bot.access.validate_sale_channels', side_effect=ShopError('Нет прав администратора')):
            self.assertEqual(await check_sale_channels_health(bot, self.db, self.cfg), 1)
            self.assertEqual(await check_sale_channels_health(bot, self.db, self.cfg), 1)
        # Deduped: only first outage check notified both admins.
        self.assertEqual(len(bot.sent), 2)
        self.assertIn('-100555', bot.sent[0][1])

        # Recovery resolves alert; next outage alerts again immediately.
        with patch('aurora_bot.access.validate_sale_channels', new_callable=AsyncMock):
            self.assertEqual(await check_sale_channels_health(bot, self.db, self.cfg), 0)
        with patch('aurora_bot.access.validate_sale_channels', side_effect=ShopError('Снова нет прав')):
            self.assertEqual(await check_sale_channels_health(bot, self.db, self.cfg), 1)
        self.assertEqual(len(bot.sent), 4)

    async def test_micro_offer_duration_issue_and_title_warning(self):
        self.assertIsNotNone(micro_offer_duration_issue({'duration_days': 7}, {'duration_days': 1}))
        self.assertIsNone(micro_offer_duration_issue({'duration_days': 7}, {'duration_days': 7}))

        # Seed micro_offer tariff with title claiming 7 days while duration_days=1 -> alerts warning.
        tid = await self.db.atomic(lambda con: con.execute(
            """INSERT INTO tariffs(title,description,rub,stars,duration_days,active,channel_ids,micro_offer)
               VALUES('Пробный доступ [7 дней]','Описание',149,125,1,0,'-100777',1)"""
        ).lastrowid)
        await self.db.set_setting('micro_offer_enabled', '1')
        await self.db.set_setting('micro_offer_tariff_id', str(tid))
        await self.db.register(501, 'lead', 'Lead', via_start=True)
        await self.db.execute("UPDATE users SET first_start_at=? WHERE user_id=501", (in_seconds(-5 * 86400),))
        await self.db.execute(
            "INSERT INTO campaign_touches(user_id,campaign,prepared_at,sent_at) VALUES(501,'winback',?,?)",
            (in_seconds(-24 * 3600), in_seconds(-24 * 3600)),
        )
        bot = _FakeBot()
        sent = await dispatch_micro_offers(bot, self.db, config=self.cfg)
        self.assertEqual(sent, 1)
        # Admin received deduped warning about title (7 дней) vs duration_days (1).
        self.assertTrue(any('7 дн.' in text and '1 дн.' in text for _, text in bot.sent))

    async def test_one_test_account_does_not_clear_all_campaign_statistics(self):
        stamp = now()
        for uid in (1001, 1002):
            await self.db.register(uid, via_start=True)
            await self.db.execute("""INSERT INTO campaign_touches(user_id,campaign,prepared_at,sent_at,clicked_at)
                VALUES(?,'cart',?,?,?)""", (uid, stamp, stamp, stamp))
        await self.db.execute('UPDATE users SET is_test=1 WHERE user_id=1002')
        await self.db.execute("""INSERT INTO campaign_touches(user_id,campaign,prepared_at,sent_at)
            VALUES(1002,'test_only',?,?)""", (stamp, stamp))
        rows = await campaign_summary(self.db, 7)
        self.assertEqual([(r['campaign'], r['sent'], r['clicked']) for r in rows], [('cart', 1, 1)])

    async def test_is_test_excludes_from_analytics_preserves_history_and_snapshots(self):
        await self.db.register(1001, 'real', 'Real', via_start=True)
        await self.db.register(1002, 'tester', 'Tester', via_start=True)
        await self.db.execute('UPDATE users SET is_test=1 WHERE user_id=1002')

        # New order for test user automatically snapshots is_test=1.
        o_real = await self.shop.create_order(1001, 1, 'cryptopay')
        o_test = await self.shop.create_order(1002, 1, 'cryptopay')
        self.assertEqual(o_real['is_test'], 0)
        self.assertEqual(o_test['is_test'], 1)
        await self.db.execute(
            "UPDATE orders SET status='paid', paid_at=?, net_rub=642.42 WHERE id IN (?,?)",
            (now(), o_real['id'], o_test['id']),
        )
        # Also test manual order-level test flag on a real user's order.
        o_manual_test = await self.shop.create_order(1001, 4, 'cryptopay')
        await self.db.execute(
            "UPDATE orders SET status='paid', paid_at=?, is_test=1, net_rub=500 WHERE id=?",
            (now(), o_manual_test['id']),
        )

        # History is never deleted.
        self.assertEqual((await self.db.read('SELECT COUNT(*) AS n FROM orders'))['n'], 3)
        self.assertEqual((await self.db.read('SELECT COUNT(*) AS n FROM users'))['n'], 2)

        # Product sales, checkout summary, cohort horizon, payment funnel, audience health exclude test data.
        ps = await product_sales(self.db, 7, 10, 0)
        self.assertEqual(sum(r['sales'] for r in ps), 1)
        self.assertEqual(ps[0]['id'], 1)

        cs = await checkout_summary(self.db, 7)
        self.assertEqual(cs['started'], 1)
        self.assertEqual(cs['bought'], 1)

        pm = await payment_methods_funnel(self.db, 7)
        self.assertEqual(pm['paid_total_orders'], 1)

        ah = await audience_health_summary(self.db, 7)
        self.assertEqual(ah['total'], 1)

        ch = await cohort_horizon_report(self.db, 7)
        self.assertEqual(ch['total_users'], 1)

        uo = await users_origin_summary(self.db)
        self.assertEqual(uo['total'], 1)
        self.assertEqual(uo['whales'], 1)

        ss = await sales_summary(self.db, 7)
        self.assertEqual((ss['paid'], ss['buyers'], ss['new_users']), (1, 1, 1))

        ue = await cohort_unit_economics(self.db, 7)
        self.assertEqual((ue['users'], ue['buyers'], ue['paid_orders']), (1, 1, 1))

        # Greeting funnel, owner_acquisition_requests, journey_summary & owner_reports exclude test user too.
        req_ts = int(__import__('time').time()) - 60
        await self.db.execute(
            "INSERT INTO greeting_events(id,chat_id,user_id,requested_at,sent_at,bot_started_at) VALUES('g1',-1001,1001,?,?,?)",
            (req_ts, now(), now()),
        )
        await self.db.execute(
            "INSERT INTO greeting_events(id,chat_id,user_id,requested_at,sent_at,bot_started_at) VALUES('g2',-1001,1002,?,?,?)",
            (req_ts, now(), now()),
        )
        self.assertEqual(await self.db.owner_acquisition_requests(req_ts - 10), 1)
        js = await journey_summary(self.db, '', 'all', 'all')
        self.assertEqual(js['payment_total'], 1)
        fs = await funnel_summary(self.db, 7)
        self.assertEqual(fs['requested'], 1)
        tr = await traffic_revenue(self.db, 7)
        self.assertEqual(tr[0]['requests'], 1)
        of = await owner_sales_funnel(self.db, 7)
        self.assertEqual(of['requests'], 1)

        # cohort_horizons.csv and cohort_daily.csv in analytical export exclude test users/orders too.
        out_path = analysis_export(self.db_path, Path(self.tmp.name), 'test_cohorts')
        with zipfile.ZipFile(out_path) as zf:
            with zf.open('cohort_horizons.csv') as f:
                ch_rows = list(csv.DictReader(io.TextIOWrapper(f, encoding='utf-8')))
            with zf.open('cohort_daily.csv') as f:
                cd_rows = list(csv.DictReader(io.TextIOWrapper(f, encoding='utf-8')))
        self.assertTrue(all(int(r['eligible']) <= 1 and int(r['buyers']) <= 1 for r in ch_rows))
        self.assertEqual(sum(int(r['users']) for r in cd_rows), 1)

    async def test_catalog_impressions_price_displayed_and_export(self):
        await self.db.register(2001, 'u2001', 'Viewer', via_start=True)
        await self.db.register(2002, 'u2002', 'TestViewer', via_start=True)
        await self.db.execute('UPDATE users SET is_test=1 WHERE user_id=2002')

        await record_catalog_impressions(
            self.db, 2001, [{'id': 1, 'rub': 747, 'stars': 480}],
            page=0, order_signature='1', layout='inline', price_displayed=False,
        )
        await record_catalog_impressions(
            self.db, 2002, [{'id': 1, 'rub': 747, 'stars': 480}],
            page=0, order_signature='1', layout='inline', price_displayed=False,
        )
        rows = await self.db.read('SELECT user_id, price_displayed FROM catalog_impressions ORDER BY user_id', many=True)
        self.assertEqual([r['price_displayed'] for r in rows], [0, 0])

        rep = await catalog_position_report(self.db, 7)
        self.assertEqual(rep['totals']['users'], 1)

        out_path = analysis_export(self.db_path, Path(self.tmp.name), 'test_flags')
        with zipfile.ZipFile(out_path) as zf:
            with zf.open('catalog_impressions.csv') as f:
                ci_rows = list(csv.DictReader(io.TextIOWrapper(f, encoding='utf-8')))
            self.assertIn('price_displayed', ci_rows[0])
            self.assertEqual(ci_rows[0]['price_displayed'], '0')
            with zf.open('users.csv') as f:
                u_rows = list(csv.DictReader(io.TextIOWrapper(f, encoding='utf-8')))
            self.assertIn('is_test', u_rows[0])
            with zf.open('orders.csv') as f:
                o_header = csv.reader(io.TextIOWrapper(f, encoding='utf-8'))
                self.assertIn('is_test', next(o_header))

    async def test_reconcile_alerts_and_admin_test_flag_toggles(self):
        # reconcile_stars alerts once when main ledger sync fails and HTML-escapes error details.
        bot = _FakeBot()
        with patch('aurora_bot.workers.reconcile_star_page', side_effect=RuntimeError('stars <boom>')):
            with self.assertRaises(RuntimeError):
                await reconcile_stars(bot, self.db, self.shop, stars_receivers=None, config=self.cfg)
            with self.assertRaises(RuntimeError):
                await reconcile_stars(bot, self.db, self.shop, stars_receivers=None, config=self.cfg)
        self.assertEqual(len(bot.sent), 2)
        self.assertIn('сверка Stars', bot.sent[0][1])
        self.assertIn('&lt;boom&gt;', bot.sent[0][1])

        # reconcile_external alerts once when reconciliation raises for an issued invoice and escapes HTML.
        await self.db.register(3001, 'extu', 'ExtUser', via_start=True)
        ext_order = await self.shop.create_order(3001, 1, 'cryptopay')
        await self.db.execute("UPDATE orders SET external_id='cp-1', reconcile_at=NULL WHERE id=?", (ext_order['id'],))
        payments = SimpleNamespace(
            crypto=SimpleNamespace(token='tok'),
            bank_adapters={},
            reconcile=AsyncMock(side_effect=RuntimeError('<502 Bad Gateway>')),
        )
        bot_ext = _FakeBot()
        await reconcile_external(self.cfg, self.db, payments, bot=bot_ext)
        await self.db.execute("UPDATE orders SET reconcile_at=NULL WHERE id=?", (ext_order['id'],))
        await reconcile_external(self.cfg, self.db, payments, bot=bot_ext)
        self.assertEqual(len(bot_ext.sent), 2)
        self.assertIn('cryptopay', bot_ext.sent[0][1])
        self.assertIn('&lt;502 Bad Gateway&gt;', bot_ext.sent[0][1])

        # process_stars_pre_checkout answers Telegram before dispatching channel failure alert.
        o_pre = await self.shop.create_order(3001, 1, 'stars')
        events = []

        class _OrderBot:
            async def send_message(self, chat_id, text, **kwargs):
                events.append(('alert', chat_id, text))

        async def _fake_answer(**kwargs):
            events.append(('answer', kwargs.get('ok')))
            return True

        query = SimpleNamespace(
            id='pq-1', currency='XTR', invoice_payload=o_pre['id'],
            from_user=SimpleNamespace(id=3001), total_amount=o_pre['amount_stars'],
            answer=AsyncMock(side_effect=_fake_answer),
        )
        with patch('aurora_bot.handlers_user.validate_sale_channels', side_effect=ShopError('Нет прав')):
            await process_stars_pre_checkout(query, self.shop, _OrderBot(), payment_bot_id=0, config=self.cfg)
        self.assertEqual(events[0], ('answer', False))
        self.assertEqual(events[1][0], 'alert')

        # Admin toggles mark order and user+all past orders with audit entries, preserving rows.
        o1 = await self.shop.create_order(3001, 1, 'stars')
        call_order = SimpleNamespace(
            data=f"adm:otest:{o1['id']}:1", from_user=SimpleNamespace(id=99),
            answer=AsyncMock(), message=SimpleNamespace(),
        )
        with patch('aurora_bot.handlers_admin.order_details', new_callable=AsyncMock):
            await toggle_order_test_flag(call_order, self.shop, self.db)
        self.assertEqual((await self.shop.order(o1['id']))['is_test'], 1)

        call_user = SimpleNamespace(
            data='adm:utest:3001:all', from_user=SimpleNamespace(id=99),
            answer=AsyncMock(), message=SimpleNamespace(),
        )
        with patch('aurora_bot.handlers_admin.user_details', new_callable=AsyncMock):
            await toggle_user_test_flag(call_user, self.db)
        self.assertEqual((await self.db.read('SELECT is_test FROM users WHERE user_id=3001'))['is_test'], 1)
        self.assertEqual((await self.db.read('SELECT COUNT(*) AS n FROM orders WHERE user_id=3001 AND is_test=0'))['n'], 0)
        self.assertEqual((await self.db.read('SELECT COUNT(*) AS n FROM orders WHERE user_id=3001'))['n'], 2)
        audit_actions = [r['action'] for r in await self.db.read('SELECT action FROM audit', many=True)]
        self.assertIn('order_test_flag', audit_actions)
        self.assertIn('user_test_flag', audit_actions)
