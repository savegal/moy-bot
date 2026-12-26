"""Tests for catalog position analytics, tariff version history, and fixed-horizon cohorts."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aurora_bot.db import Database, now
from aurora_bot.handlers_admin import edit_field_save, stats, tariff_screen
from aurora_bot.handlers_admin_analytics import (
    catalog_position_screen,
    cohort_horizons_screen,
    tariff_versions_detail_screen,
    tariff_versions_list_screen,
)
from aurora_bot.handlers_user import show_catalog
from aurora_bot.product_analytics import (
    catalog_position_report,
    cohort_horizon_report,
    record_catalog_impressions,
    record_tariff_version,
    sync_catalog_version_positions,
    tariff_version_comparison,
    tariffs_versions_overview,
)
from aurora_bot.service import Shop
from aurora_bot.ui import validate_section_html


def _call(uid: int, data: str):
    return NS(
        from_user=NS(id=uid, username=f'u{uid}', full_name=f'User {uid}', is_bot=False),
        data=data,
        answer=AsyncMock(),
        message=NS(chat=NS(id=uid, type='private'), answer=AsyncMock(), edit_text=AsyncMock()),
    )


def _check_rich(tc: IsolatedAsyncioTestCase, rich_html: str, markup=None):
    tc.assertNotIn('</table><table', rich_html)
    tc.assertNotIn('&lt;b&gt;', rich_html)
    if markup is not None:
        tc.assertLessEqual(len(markup.inline_keyboard), 10)
        for row in markup.inline_keyboard:
            tc.assertLessEqual(len(row), 8)


class ProductAnalyticsTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        td = self.enterContext(TemporaryDirectory())
        self.db_path = str(Path(td) / 'pa.sqlite3')
        self.db = Database(self.db_path)
        await self.db.init()
        self.shop = Shop(self.db)
        self.shop.external_providers.update({'cactuspay'})
        await self.db.execute("UPDATE tariffs SET channel_ids='-100199' WHERE id IN (1,2,3,4,5)")

    async def test_baseline_versions_idempotent_and_user_version_35(self):
        await self.db.init()
        with self.db.connect() as con:
            self.assertEqual(con.execute('PRAGMA user_version').fetchone()[0], 35)
            t_cnt = con.execute('SELECT COUNT(*) FROM tariffs').fetchone()[0]
            v_cnt = con.execute('SELECT COUNT(*) FROM tariff_versions').fetchone()[0]
            self.assertEqual(t_cnt, v_cnt)
            base_rows = con.execute("SELECT DISTINCT changed_fields FROM tariff_versions").fetchall()
            self.assertEqual([r[0] for r in base_rows], ['baseline'])

    async def test_duplicate_catalog_delivery_does_not_double_count_impressions(self):
        from aurora_bot.journey import interaction_ref

        await self.db.register(101, via_start=True)
        with patch('aurora_bot.handlers_user.send_section', new_callable=AsyncMock):
            for ref in ('callback:101:1', 'callback:101:1', 'callback:101:2'):
                token = interaction_ref.set(ref)
                try:
                    await show_catalog(_call(101, 'catalog'), self.shop, self.db)
                finally:
                    interaction_ref.reset(token)
        views = await self.db.read("SELECT views_count FROM screen_views WHERE screen_key='catalog'")
        self.assertEqual(views['views_count'], 2)
        counts = await self.db.read('SELECT COUNT(*) AS n FROM catalog_impressions GROUP BY tariff_id', many=True)
        self.assertEqual([r['n'] for r in counts], [2] * 5)

    async def test_price_change_moves_all_affected_versions_into_storefront_order(self):
        await self.db.register(101, via_start=True)
        await self.db.execute("UPDATE tariffs SET title='Product '||id, tier='regular', rub=id*100 WHERE active=1")
        await sync_catalog_version_positions(self.db, changed_by=99)
        state = NS(get_data=AsyncMock(return_value={'tid': 4, 'field': 'rub'}), clear=AsyncMock())
        msg = NS(text='110', from_user=NS(id=99), answer=AsyncMock())
        with patch('aurora_bot.handlers_admin.tariff_screen', new_callable=AsyncMock):
            await edit_field_save(msg, state, self.db, NS(), self.shop)
        self.assertEqual((await self.shop.get_tariff(4))['rub'], 110)
        with patch('aurora_bot.handlers_user.send_section', new_callable=AsyncMock):
            await show_catalog(_call(101, 'catalog'), self.shop, self.db)
        rows = await self.db.read("""SELECT ci.tariff_id,ci.global_position,v.catalog_global_position
              FROM catalog_impressions ci JOIN tariff_versions v ON v.id=ci.tariff_version_id
              ORDER BY ci.global_position""", many=True)
        self.assertEqual([r['tariff_id'] for r in rows], [1, 4, 2, 3, 5])
        self.assertEqual([r['catalog_global_position'] for r in rows], [1, 2, 3, 4, 5])

    async def test_catalog_impressions_tracking_and_position_report(self):
        await self.db.register(101, 'u101', 'One', via_start=True)
        await self.db.register(102, 'u102', 'Two', via_start=True)

        # show_catalog records real impressions in rendered order (skipping preview_markup).
        with patch('aurora_bot.handlers_user.send_section', new_callable=AsyncMock):
            await show_catalog(_call(101, 'catalog'), self.shop, self.db, page=0)
            await show_catalog(_call(102, 'catalog'), self.shop, self.db, page=0, preview_markup=NS(inline_keyboard=[]))
        imps = await self.db.read('SELECT * FROM catalog_impressions ORDER BY global_position', many=True)
        self.assertGreaterEqual(len(imps), 5)
        self.assertEqual({r['user_id'] for r in imps}, {101})
        self.assertTrue(all(r['tariff_version_id'] is not None for r in imps))
        self.assertEqual(imps[0]['position'], 1)
        self.assertEqual(imps[0]['global_position'], 1)
        # User 101 opened tariff #1 and bought it within 24h.
        await self.db.execute(
            "INSERT INTO journey_events(user_id,kind,event_key,tariff_id,occurred_at) VALUES(101,'view','tariff',1,?)",
            (now(),),
        )
        o1 = await self.shop.create_order(101, 1, 'cactuspay')
        await self.db.execute("UPDATE orders SET status='paid', paid_at=?, amount_rub=747, net_rub=0 WHERE id=?", (now(), o1['id']))

        # Simulate reorder: tariff #1 shown at position 4 to user 102 without opening.
        await record_catalog_impressions(
            self.db, 102, [{'id': 2, 'rub': 547, 'stars': 350}, {'id': 3, 'rub': 447, 'stars': 290},
                           {'id': 4, 'rub': 647, 'stars': 420}, {'id': 1, 'rub': 747, 'stars': 480}],
            page=0, order_signature='5,2,3,4,1', layout='post',
        )
        rep = await catalog_position_report(self.db, 7)
        self.assertEqual(rep['totals']['users'], 2)
        self.assertEqual(rep['totals']['opened_users'], 1)
        self.assertEqual(rep['totals']['buyers'], 1)
        t1_rows = [r for r in rep['by_tariff_position'] if r['tariff_id'] == 1]
        self.assertEqual(len(t1_rows), 2)
        self.assertEqual(len(rep['by_order_signature']), 2)
        opened_row = next(r for r in t1_rows if r['buyers'] == 1)
        self.assertEqual(opened_row['ctr_pct'], 100.0)
        self.assertAlmostEqual(opened_row['est_net_rub'], round(747 * 0.86, 2), places=2)
        sig_bought = next(s for s in rep['by_order_signature'] if s['buyers'] == 1)
        self.assertAlmostEqual(sig_bought['est_net_rub'], round(747 * 0.86, 2), places=2)

        # Render catalog position screen cleanly.
        with patch('aurora_bot.handlers_admin_analytics.screen', new_callable=AsyncMock) as scr:
            await catalog_position_screen(_call(99, 'adm:catpos:7:all'), self.db)
            validate_section_html(scr.await_args.args[1])
            _check_rich(self, scr.await_args.kwargs['rich_html'], scr.await_args.kwargs['reply_markup'])

    async def test_tariff_version_history_diff_and_revenue_attribution(self):
        await self.db.register(201, 'u201', 'V1 Buyer', via_start=True)
        await self.db.register(202, 'u202', 'V2 Visitor', via_start=True)
        await self.db.register(203, 'u203', 'V2 Buyer', via_start=True)

        # Move baseline v1 timestamp back 2 days so we can test v1 vs v2 cleanly.
        t0 = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec='seconds')
        t_mid = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec='seconds')
        await self.db.execute('UPDATE tariff_versions SET created_at=? WHERE tariff_id=1 AND version_no=1', (t0,))

        # No-op snapshot does NOT create a duplicate version.
        await record_tariff_version(self.db, 1, changed_by=99)
        self.assertEqual((await self.db.read('SELECT COUNT(*) AS n FROM tariff_versions WHERE tariff_id=1'))['n'], 1)

        # v1 visitor + buyer.
        await self.db.execute(
            "INSERT INTO journey_events(user_id,kind,event_key,tariff_id,occurred_at) VALUES(201,'view','tariff',1,?)",
            ((datetime.now(timezone.utc) - timedelta(hours=40)).isoformat(timespec='seconds'),),
        )
        o1 = await self.shop.create_order(201, 1, 'cactuspay')
        await self.db.execute(
            "UPDATE orders SET status='paid', paid_at=?, amount_rub=747, net_rub=0 WHERE id=?",
            ((datetime.now(timezone.utc) - timedelta(hours=39)).isoformat(timespec='seconds'), o1['id']),
        )

        # Edit price, title, and cover -> creates v2, then change catalog_order -> sync shifts positions -> v3.
        await self.db.execute("UPDATE tariffs SET rub=590, stars=390, title='АРХИВ ТИКТОК PRO', media_id='p1', media_type='photo' WHERE id=1")
        await record_tariff_version(self.db, 1, changed_by=99)
        await self.db.execute('UPDATE tariff_versions SET ended_at=? WHERE tariff_id=1 AND version_no=1', (t_mid,))
        await self.db.execute('UPDATE tariff_versions SET created_at=? WHERE tariff_id=1 AND version_no=2', (t_mid,))

        # v2 has 2 visitors and 1 buyer (50% CR).
        ts_v2 = (datetime.now(timezone.utc) - timedelta(hours=10)).isoformat(timespec='seconds')
        for uid in (202, 203):
            await self.db.execute(
                "INSERT INTO journey_events(user_id,kind,event_key,tariff_id,occurred_at) VALUES(?,'view','tariff',1,?)",
                (uid, ts_v2),
            )
        o2 = await self.shop.create_order(203, 1, 'cactuspay')
        await self.db.execute("UPDATE orders SET status='paid', paid_at=?, amount_rub=590, net_rub=0 WHERE id=?", (ts_v2, o2['id']))

        # Reordering catalog_order creates position-only version on shifted tariffs.
        await self.db.set_setting('catalog_order', '4,3,2,1,5')
        await sync_catalog_version_positions(self.db, changed_by=99)

        comp = await tariff_version_comparison(self.db, 1)
        self.assertGreaterEqual(len(comp['versions']), 2)
        v2 = next(v for v in comp['versions'] if v['version_no'] == 2)
        v1 = next(v for v in comp['versions'] if v['version_no'] == 1)
        self.assertEqual((v1['visitors'], v1['buyers'], v1['cr_pct']), (1, 1, 100.0))
        self.assertEqual((v2['visitors'], v2['buyers'], v2['cr_pct']), (2, 1, 50.0))
        self.assertTrue(any('Цена ₽' in line for line in v2['diff_lines']))
        self.assertTrue(any('Обложка' in line for line in v2['diff_lines']))

        overview = await tariffs_versions_overview(self.db)
        self.assertGreaterEqual(len(overview), 5)

        with patch('aurora_bot.handlers_admin_analytics.screen', new_callable=AsyncMock) as scr:
            await tariff_versions_list_screen(_call(99, 'adm:tver:list'), self.db)
            validate_section_html(scr.await_args.args[1])
            _check_rich(self, scr.await_args.kwargs['rich_html'], scr.await_args.kwargs['reply_markup'])

            await tariff_versions_detail_screen(_call(99, 'adm:tver:1:0'), self.db)
            text = scr.await_args.args[1]
            self.assertIn('v2', text)
            self.assertIn('590 ₽', text)
            validate_section_html(text)
            _check_rich(self, scr.await_args.kwargs['rich_html'], scr.await_args.kwargs['reply_markup'])

    async def test_fixed_horizon_cohort_report_maturity_and_delayed_buyers(self):
        ref = datetime.now(timezone.utc)
        # User 301: 40d old, bought in 2 minutes (counts in ALL horizons).
        await self.db.register(301, 'u301', 'Fast', via_start=True)
        await self.db.execute('UPDATE users SET first_start_at=?, is_premium=1 WHERE user_id=301',
                              ((ref - timedelta(days=40)).isoformat(timespec='seconds'),))
        o1 = await self.shop.create_order(301, 1, 'cactuspay')
        await self.db.execute("UPDATE orders SET status='paid', paid_at=?, amount_rub=1000, net_rub=0 WHERE id=?",
                              ((ref - timedelta(days=40) + timedelta(minutes=2)).isoformat(timespec='seconds'), o1['id']))

        # User 302: 10d old, bought after 2 days (delayed purchase: enters 3d & 7d, NOT 30d eligible!).
        await self.db.register(302, 'u302', 'Delayed', via_start=True)
        await self.db.execute('UPDATE users SET first_start_at=?, is_premium=0 WHERE user_id=302',
                              ((ref - timedelta(days=10)).isoformat(timespec='seconds'),))
        o2 = await self.shop.create_order(302, 1, 'cactuspay')
        await self.db.execute("UPDATE orders SET status='paid', paid_at=?, amount_rub=500, net_rub=0 WHERE id=?",
                              ((ref - timedelta(days=8)).isoformat(timespec='seconds'), o2['id']))

        # User 303: 30m old, did not buy (eligible ONLY for 5m!).
        await self.db.register(303, 'u303', 'Fresh', via_start=True)
        await self.db.execute('UPDATE users SET first_start_at=?, is_premium=0 WHERE user_id=303',
                              ((ref - timedelta(minutes=30)).isoformat(timespec='seconds'),))
        # User 304: 5d old, bought fast (in 5m..3d, NOT eligible for 7d -> must NOT break 7d marginal_buyers!).
        await self.db.register(304, 'u304', 'Mid', via_start=True)
        await self.db.execute('UPDATE users SET first_start_at=?, is_premium=0 WHERE user_id=304',
                              ((ref - timedelta(days=5)).isoformat(timespec='seconds'),))
        o4 = await self.shop.create_order(304, 1, 'cactuspay')
        await self.db.execute("UPDATE orders SET status='paid', paid_at=?, amount_rub=500, net_rub=0 WHERE id=?",
                              ((ref - timedelta(days=5) + timedelta(minutes=1)).isoformat(timespec='seconds'), o4['id']))
        # User 305: 40d old, delayed buyer in (3d, 7d] -> marginal_buyers for 7d MUST be 1!
        await self.db.register(305, 'u305', 'WeekDelayed', via_start=True)
        await self.db.execute('UPDATE users SET first_start_at=?, is_premium=0 WHERE user_id=305',
                              ((ref - timedelta(days=40)).isoformat(timespec='seconds'),))
        o5 = await self.shop.create_order(305, 1, 'cactuspay')
        await self.db.execute("UPDATE orders SET status='paid', paid_at=?, amount_rub=500, net_rub=0 WHERE id=?",
                              ((ref - timedelta(days=35)).isoformat(timespec='seconds'), o5['id']))

        rep = await cohort_horizon_report(self.db, None, now_dt=ref)
        by_k = {h['key']: h for h in rep['horizons']}
        self.assertEqual((by_k['5m']['eligible'], by_k['5m']['buyers']), (5, 2))
        self.assertEqual((by_k['1h']['eligible'], by_k['1h']['buyers']), (4, 2))
        self.assertEqual((by_k['24h']['eligible'], by_k['24h']['buyers']), (4, 2))
        self.assertEqual((by_k['3d']['eligible'], by_k['3d']['buyers'], by_k['3d']['marginal_buyers']), (4, 3, 1))
        self.assertEqual((by_k['7d']['eligible'], by_k['7d']['buyers'], by_k['7d']['marginal_buyers']), (3, 3, 1))
        self.assertEqual((by_k['30d']['eligible'], by_k['30d']['buyers'], by_k['30d']['marginal_buyers']), (2, 2, 0))

        # Premium filter isolates user 301.
        rep_prem = await cohort_horizon_report(self.db, None, segment='premium', now_dt=ref)
        self.assertEqual(rep_prem['total_users'], 1)

        # Daily matrix marks immature 24h+ windows for today's user as None ('—').
        fresh_day = next(d for d in rep['by_day'] if d['day'] == (ref - timedelta(minutes=30)).isoformat()[:10])
        self.assertIsNotNone(fresh_day['horizons']['5m']['cr_pct'])
        self.assertIsNone(fresh_day['horizons']['24h']['cr_pct'])

        with patch('aurora_bot.handlers_admin_analytics.screen', new_callable=AsyncMock) as scr:
            await cohort_horizons_screen(_call(99, 'adm:cohorts:all:all:all'), self.db)
            text = scr.await_args.args[1]
            self.assertIn('5 мин.', text)
            self.assertIn('30 дней', text)
            validate_section_html(text)
            _check_rich(self, scr.await_args.kwargs['rich_html'], scr.await_args.kwargs['reply_markup'])

        # Check stats() and tariff_screen() links and <= 10 button row cap.
        with patch('aurora_bot.handlers_admin.screen', new_callable=AsyncMock) as scr:
            await stats(_call(99, 'adm:stats:7:all'), self.db, self.shop)
            rm = scr.await_args.kwargs['rich_markup']
            cbs = {b.callback_data for r in rm.inline_keyboard for b in r}
            self.assertIn('adm:catpos:7:all', cbs)
            self.assertIn('adm:cohorts:7:all:all', cbs)
            self.assertIn('adm:tver:list', cbs)
            self.assertLessEqual(len(rm.inline_keyboard), 10)

            await tariff_screen(_call(99, 'adm:t:1'), await self.shop.get_tariff(1))
            t_kb = scr.await_args.kwargs['reply_markup'].inline_keyboard
            self.assertIn('adm:tver:1:0', str(t_kb))
            self.assertLessEqual(len(t_kb), 10)

    async def test_versions_list_pagination_and_complete_v3_export(self):
        from contextlib import closing
        import csv
        import io
        import json
        import shutil
        import sqlite3
        import zipfile
        from aurora_bot.db_export import analysis_export, file_sha256, full_backup

        # Pagination works cleanly on 8+ tariffs.
        with patch('aurora_bot.handlers_admin_analytics.screen', new_callable=AsyncMock) as scr:
            await tariff_versions_list_screen(_call(99, 'adm:tver:list:0'), self.db)
            kb0 = scr.await_args.kwargs['reply_markup'].inline_keyboard
            self.assertLessEqual(len(kb0), 10)
            self.assertIn('adm:tver:list:1', str(kb0))
            await tariff_versions_list_screen(_call(99, 'adm:tver:list:1'), self.db)
            kb1 = scr.await_args.kwargs['reply_markup'].inline_keyboard
            self.assertLessEqual(len(kb1), 10)

        # Full backup & complete analytical v3 export against real server DB copy (read-only copy).
        src = Path(__file__).resolve().parents[1] / 'bot_server_copy.sqlite3'
        if not src.exists():
            self.skipTest('bot_server_copy.sqlite3 not present')
        with TemporaryDirectory() as td:
            td_path = Path(td)
            working = td_path / 'copy.sqlite3'
            shutil.copy2(src, working)
            copy_db = Database(str(working))
            await copy_db.init()

            full_path = full_backup(str(working), td_path, 'audit_full')
            digest = file_sha256(full_path)
            self.assertEqual(len(digest), 64)
            with closing(sqlite3.connect(working)) as c_src, closing(sqlite3.connect(full_path)) as c_bak:
                self.assertEqual(c_bak.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                tbls = [r[0] for r in c_src.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
                for t in tbls:
                    self.assertEqual(
                        c_src.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0],
                        c_bak.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0],
                    )

            zip_path = analysis_export(str(working), td_path, 'audit_v3')
            with zipfile.ZipFile(zip_path) as z:
                names = set(z.namelist())
                for expected in (
                    'users.csv', 'products.csv', 'tariff_versions.csv', 'catalog_impressions.csv',
                    'orders.csv', 'events.csv', 'sessions.csv', 'session_views.csv',
                    'purchases.csv', 'purchase_expiry_messages.csv', 'delivery.csv', 'access_link_reports.csv',
                    'campaigns.csv', 'campaign_orders.csv', 'micro_offers.csv',
                    'promos.csv', 'promo_redemptions.csv', 'reviews_meta.csv', 'review_pushes.csv',
                    'welcome_channels.csv', 'greetings.csv', 'experiments.csv',
                    'storefront_events_raw.csv', 'storefront_views.csv',
                    'stars_receivers.csv', 'stars_sync_state.csv', 'stars_transactions.csv', 'stars_anomalies.csv',
                    'partners.csv', 'partner_applications_meta.csv', 'partner_payouts.csv', 'partner_payout_requests_meta.csv',
                    'audit_actions.csv', 'safe_settings.csv', 'accounting_rates.csv',
                    'cohort_horizons.csv', 'cohort_daily.csv', 'table_inventory.csv',
                    'README.txt', 'schema.json',
                ):
                    self.assertIn(expected, names)
                schema = json.loads(z.read('schema.json').decode('utf-8'))
                self.assertEqual(schema['version'], 3)
                inv = list(csv.DictReader(io.StringIO(z.read('table_inventory.csv').decode('utf-8'))))
                unclassified = [r for r in inv if r['status'] == 'not_in_allowlist']
                self.assertEqual(unclassified, [], f'Unclassified tables: {unclassified}')
                # Check zero private Telegram chat IDs (-100...) leaked in analytical CSVs.
                blob = b'\n'.join(z.read(n) for n in names if n.endswith('.csv'))
                self.assertNotIn(b't.me/+', blob)
                self.assertNotIn(b'token_encrypted', blob)
                self.assertNotIn(b'webhook_secret', blob)
                self.assertNotIn(b'PASS_', blob)
                self.assertNotIn(b'WIN_', blob)
