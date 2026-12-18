"""Tests for passive screen views tracking, behavioral analytics, and admin view reports."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from aurora_bot.analytics import (
    behavior_insights_report,
    payment_methods_funnel,
    record_screen_view,
    screen_views_summary,
    storefront_conversion_summary,
    tariff_deep_dive,
    tariff_preview_views_report,
    tariff_views_report,
    users_origin_summary,
)
from aurora_bot.config import Config
from aurora_bot.db import Database, in_seconds, now
from aurora_bot.handlers_admin import (
    _fmt_duration_short,
    section_preview,
    stats,
    tariff_views_detail,
    user_card,
    user_list,
    views_behavior_report,
    views_payments_report,
    views_preview_report,
    views_report,
)
from aurora_bot.handlers_user import (
    _send_checkout_screen,
    _send_profile,
    access_card,
    info_message,
    my_accesses,
    my_orders,
    pay_options,
    profile_callback,
    profile_message,
    render_help_message,
    render_home,
    render_info,
    render_stats,
    reviews_fallback,
    send_review_gallery,
    show_catalog,
    tariff_card,
    tariff_preview,
)
from aurora_bot.service import Shop
from aurora_bot.storefront import INLINE_LAYOUT, POST_LAYOUT, storefront_scope
from aurora_bot.ui import _utf16_len, validate_section_html


class ScreenViewsAnalyticsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / 'views.sqlite3'
        self.db = Database(str(self.db_path))
        await self.db.init()
        self.shop = Shop(self.db)
        self.shop.external_providers.add('cactuspay')
        self.shop.retryable_invoice_providers.add('cactuspay')
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111' WHERE id IN (1, 2, 3, 4, 5)")
        await self.db.set_setting('help_visible', '1')
        await self.db.set_setting('reviews_visible', '1')
        await self.db.set_setting('contacts_visible', '1')

    def user_obj(self, user_id: int, name: str = 'User', *, is_bot: bool = False):
        return NS(id=user_id, username=f'u{user_id}', full_name=name, is_bot=is_bot, is_premium=False)

    def user_call(self, user_id: int, data: str, *, name: str = 'User', is_bot: bool = False):
        user = self.user_obj(user_id, name, is_bot=is_bot)
        msg = NS(
            chat=NS(id=user_id, type='private'),
            from_user=NS(id=999, is_bot=True),
            is_topic_message=False,
            message_thread_id=None,
            business_connection_id=None,
            rich_message=None,
            reply_markup=None,
            bot=None,
            answer=AsyncMock(),
            answer_photo=AsyncMock(),
            answer_video=AsyncMock(),
            answer_animation=AsyncMock(),
            edit_text=AsyncMock(),
        )
        return NS(data=data, from_user=user, message=msg, bot=NS(), answer=AsyncMock())

    async def test_schema_and_v35_migration_keep_user_version_and_no_fks(self):
        with closing(sqlite3.connect(self.db_path)) as con:
            self.assertEqual(con.execute('PRAGMA user_version').fetchone()[0], 35)
            self.assertEqual(con.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual(con.execute('PRAGMA foreign_key_list(screen_views)').fetchall(), [])
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            indexes = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertIn('screen_views', tables)
        self.assertTrue({
            'screen_views_key_last',
            'screen_views_last_user',
            'screen_views_first_tariff',
            'orders_status_paid',
        }.issubset(indexes))

        # Simulate pre-feature v35 database without screen_views and verify idempotent upgrade.
        await self.db.execute('DROP TABLE screen_views')
        await self.db.execute('DROP INDEX orders_status_paid')
        await self.db.execute('PRAGMA user_version=35')
        await self.db.register(777, 'keep', 'Keep Data', via_start=True)

        reopened = Database(str(self.db_path))
        await reopened.init()
        with closing(sqlite3.connect(self.db_path)) as con:
            self.assertEqual(con.execute('PRAGMA user_version').fetchone()[0], 35)
            self.assertEqual(con.execute('PRAGMA foreign_key_check').fetchall(), [])
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            indexes = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertIn('screen_views', tables)
        self.assertTrue({
            'screen_views_key_last',
            'screen_views_last_user',
            'screen_views_first_tariff',
            'orders_status_paid',
        }.issubset(indexes))
        self.assertEqual((await reopened.read('SELECT name FROM users WHERE user_id=777'))['name'], 'Keep Data')

    async def test_v35_storefront_history_keeps_original_layout_across_restarts(self):
        await self.db.register(777, via_start=True)
        await record_screen_view(self.db, 777, 'catalog')
        await record_screen_view(self.db, 777, 'checkout', 1)
        order = await self.shop.create_order(777, 1, 'stars')
        await self.shop.settle_stars(order['id'], 777, order['amount_stars'], 'legacy-charge')
        await self.db.execute('DROP TABLE storefront_views')
        await self.db.execute('ALTER TABLE orders DROP COLUMN storefront_layout')
        await self.db.execute('PRAGMA user_version=35')

        await self.db.init()
        with storefront_scope(INLINE_LAYOUT, 777):
            await record_screen_view(self.db, 777, 'tariff', 2)
            second = await self.shop.create_order(777, 2, 'stars')
        await self.db.init()
        report = await storefront_conversion_summary(self.db, None)
        self.assertEqual(report[POST_LAYOUT]['checkout_buyers'], 1)
        self.assertEqual(report[POST_LAYOUT]['paid_orders'], 1)
        self.assertEqual(report[INLINE_LAYOUT]['visitors'], 1)
        self.assertEqual(report[INLINE_LAYOUT]['paid_orders'], 0)
        self.assertEqual((await self.shop.order(order['id']))['storefront_layout'], POST_LAYOUT)
        self.assertEqual((await self.shop.order(second['id']))['storefront_layout'], INLINE_LAYOUT)

    async def test_unique_views_counting_review_branches_and_exclusions(self):
        bot = NS(
            id=123,
            get_me=AsyncMock(return_value=NS(username='test_bot')),
            get_chat=AsyncMock(return_value=NS(type='channel', username=None, active_usernames=None)),
            get_chat_member=AsyncMock(return_value=NS(status='administrator', can_invite_users=True, can_restrict_members=True)),
            create_invoice_link=AsyncMock(return_value='https://t.me/$stars_inv'),
        )
        cfg = Config('123:mock', frozenset({999}))
        await self.db.execute(
            "INSERT INTO reviews(media_id, media_type, caption, active, created_at) VALUES('rev-1', 'photo', 'Cool', 1, ?)",
            (now(),),
        )

        # Open screens as user 101 WITHOUT prior db.register(101) for info/help/catalog/stats/reviews.
        with patch('aurora_bot.handlers_user.send_section', new_callable=AsyncMock), \
             patch('aurora_bot.handlers_user.send_rich_card', new_callable=AsyncMock, side_effect=[True, False, True, False]), \
             patch('aurora_bot.handlers_user.safe_send_media', new_callable=AsyncMock, return_value=True):
            for i in range(4):
                await show_catalog(self.user_call(101, 'catalog'), self.shop, self.db)
                await tariff_card(self.user_call(101, 'tariff:1'), self.shop)
                await tariff_preview(self.user_call(101, 'preview:1'), self.shop)
                await render_stats(self.user_call(101, 'stats'), self.shop, self.db)
                await render_help_message(self.user_call(101, 'help_menu'), self.db, bot, cfg)
                await info_message(self.user_call(101, 'info'), self.db)
                # Alternate rich gallery vs legacy safe_send_media fallback across iterations.
                await send_review_gallery(self.user_call(101, 'contact:reviews'), self.db, gallery=(i % 2 == 0))

        # Also verify reviews_fallback URL card records 'reviews' when no active reviews exist.
        await self.db.execute('UPDATE reviews SET active=0')
        await self.db.set_setting('reviews_url', 'https://t.me/reviews_channel')
        with patch('aurora_bot.handlers_user.send_section', new_callable=AsyncMock):
            await reviews_fallback(self.user_call(101, 'contact:reviews'), self.db, self.shop)
            # When reviews_url is missing too, nothing should be recorded.
            await self.db.set_setting('reviews_url', '')
            await reviews_fallback(self.user_call(202, 'contact:reviews'), self.db, self.shop)

        # Verify total > 1 unavailable photo fallback branch records 'reviews' for a fresh user (505).
        from aiogram.types import Message as TgMessage
        await self.db.execute('UPDATE reviews SET active=1')
        await self.db.execute(
            "INSERT INTO reviews(media_id, media_type, caption, active, created_at) VALUES('rev-2', 'photo', 'Cool2', 1, ?)",
            (now(),),
        )
        call_505 = self.user_call(505, 'review_view:0')
        call_505.message = TgMessage.model_construct(message_id=10, chat=NS(id=505, type='private'))
        with patch('aurora_bot.handlers_user.send_rich_card', new_callable=AsyncMock, return_value=False), \
             patch('aurora_bot.handlers_user.safe_send_media', new_callable=AsyncMock, return_value=False), \
             patch.object(TgMessage, 'answer', new_callable=AsyncMock):
            delivered = await send_review_gallery(call_505, self.db, gallery=False)
            self.assertTrue(delivered)
        self.assertIsNotNone(
            await self.db.read("SELECT 1 FROM screen_views WHERE user_id=505 AND screen_key='reviews' AND tariff_id=0")
        )
        await self.db.execute('DELETE FROM screen_views WHERE user_id=505')

        # User 101 opens checkout for tariff 1.
        with patch('aurora_bot.handlers_user.send_section', new_callable=AsyncMock):
            await pay_options(self.user_call(101, 'pay_options:1'), bot, self.shop, self.db)

        # User 202 opens only catalog, tariff:1, reviews (skipping help & info).
        await self.db.execute('UPDATE reviews SET active=1')
        with patch('aurora_bot.handlers_user.send_section', new_callable=AsyncMock), \
             patch('aurora_bot.handlers_user.send_rich_card', new_callable=AsyncMock, return_value=True):
            await show_catalog(self.user_call(202, 'catalog'), self.shop, self.db)
            await tariff_card(self.user_call(202, 'tariff:1'), self.shop)
            await send_review_gallery(self.user_call(202, 'contact:reviews'), self.db)

        # Check exact views_count for 101 and uniqueness across 101 + 202.
        row_cat = await self.db.read("SELECT * FROM screen_views WHERE user_id=101 AND screen_key='catalog' AND tariff_id=0")
        self.assertEqual(row_cat['views_count'], 4)
        self.assertLessEqual(row_cat['first_viewed_at'], row_cat['last_viewed_at'])
        row_rev = await self.db.read("SELECT * FROM screen_views WHERE user_id=101 AND screen_key='reviews' AND tariff_id=0")
        self.assertEqual(row_rev['views_count'], 5)

        summary = await screen_views_summary(self.db, 7)
        self.assertEqual(summary['screens']['catalog']['users'], 2)
        self.assertEqual(summary['screens']['reviews']['users'], 2)
        self.assertEqual(summary['screens']['help']['users'], 1)
        self.assertEqual(summary['screens']['info']['users'], 1)
        self.assertEqual(summary['screens']['stats']['users'], 1)
        self.assertEqual(summary['micro_funnel']['any_tariff'], 2)
        self.assertEqual(summary['micro_funnel']['any_preview'], 1)
        self.assertEqual(summary['micro_funnel']['any_checkout'], 1)

        # Strictly excluded screens + admin previews + bot users must insert 0 rows.
        before_rows = await self.db.read('SELECT COUNT(*) AS n FROM screen_views')
        order = await self.shop.create_order(101, 1, 'stars')
        await self.shop.settle_stars(order['id'], 101, order['amount_stars'], 'chg-excl-1')
        purchase = (await self.shop.purchases(101))[0]

        with patch('aurora_bot.handlers_user.send_section', new_callable=AsyncMock), \
             patch('aurora_bot.handlers_user.send_rich_card', new_callable=AsyncMock, return_value=True), \
             patch('aurora_bot.handlers_user.refresh_project_menu', new_callable=AsyncMock):
            await render_home(self.user_call(303, 'home'), self.db, cfg)
            await _send_profile(self.user_call(303, 'profile').message, self.user_obj(303), self.shop, self.db, cfg)
            await profile_message(NS(from_user=self.user_obj(303), answer=AsyncMock()), self.shop, self.db, cfg)
            await profile_callback(self.user_call(303, 'profile'), self.shop, self.db, cfg)
            await my_accesses(self.user_call(101, 'accesses'), self.shop)
            await access_card(self.user_call(101, f"access_card:{purchase['id']}"), self.shop)
            await my_orders(self.user_call(101, 'my_orders'), self.db)

            # Bot user on tracked screen is ignored.
            await show_catalog(self.user_call(404, 'catalog', is_bot=True), self.shop, self.db)

            # Admin section previews (including minimal payment order dict without user_id/tariff_id).
            for sec in ('catalog', 'info', 'help', 'stats', 'payment'):
                adm_call = self.user_call(999, f'adm:spreview:{sec}')
                adm_call.bot = bot
                await section_preview(adm_call, self.db, bot, self.shop, cfg)
            await render_info(self.user_call(999, 'info'), self.db, preview_markup=NS(inline_keyboard=[]))
            await _send_checkout_screen(
                self.user_call(999, 'pay').message, self.db,
                {'amount_stars': 10, 'amount_rub': 20, 'duration_days': 0, 'promo_code': ''},
                'https://t.me/$inv', title='Test', crypto_cb='', back_cb='',
                preview_markup=NS(inline_keyboard=[]),
            )
            await send_review_gallery(self.user_call(999, 'adm:rpush:gallery:0'), self.db, admin_preview=True)

            # Inactive tariff returns alert and records 0 rows.
            await self.db.execute('UPDATE tariffs SET active=0 WHERE id=2')
            await tariff_card(self.user_call(303, 'tariff:2'), self.shop)

        after_rows = await self.db.read('SELECT COUNT(*) AS n FROM screen_views')
        self.assertEqual(after_rows['n'], before_rows['n'])

    async def test_time_to_purchase_buckets_renewals_refunds_and_edge_cases(self):
        base = datetime.now(timezone.utc) - timedelta(days=40)
        t_start = (base - timedelta(hours=2)).isoformat(timespec='seconds')
        delays = [
            (101, 300),      # 5 min -> fast_15m
            (102, 600),      # 10 min -> fast_15m
            (103, 259200),   # 3 days -> slow_3h
        ]
        for uid, sec in delays:
            await self.db.register(uid, f'u{uid}', f'U{uid}', via_start=True)
            await self.db.execute('UPDATE users SET first_start_at=? WHERE user_id=?', (t_start, uid))
            view_dt = base
            paid_dt = base + timedelta(seconds=sec)
            await self.db.execute(
                """INSERT INTO screen_views(user_id, screen_key, tariff_id, first_viewed_at, last_viewed_at, views_count)
                   VALUES(?, 'tariff', 1, ?, ?, 1)""",
                (uid, view_dt.isoformat(timespec='seconds'), view_dt.isoformat(timespec='seconds')),
            )
            order = await self.shop.create_order(uid, 1, 'stars')
            await self.shop.settle_stars(order['id'], uid, order['amount_stars'], f'chg-{uid}', paid_at=paid_dt)

        # User 101 buys a renewal 38 days later (2 days ago) -> must NOT distort all-time median/avg or appear in 7d time_samples.
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE user_id=101', (in_seconds(-1),))
        renewal_dt = base + timedelta(days=38)
        ren = await self.shop.create_order(101, 1, 'stars')
        await self.shop.settle_stars(ren['id'], 101, ren['amount_stars'], 'chg-ren-101', paid_at=renewal_dt)

        # Refunded user, admin grant, direct buyer without view, and view-after-pay user.
        for uid in (104, 105, 106, 107):
            await self.db.register(uid, via_start=True)
        ref_ord = await self.shop.create_order(104, 1, 'stars')
        await self.shop.settle_stars(ref_ord['id'], 104, ref_ord['amount_stars'], 'chg-ref-104', paid_at=base)
        await self.shop.refund_stars('chg-ref-104', ref_ord['amount_stars'])

        adm_ord = await self.shop.create_order(105, 1, 'admin')
        await self.shop.settle(adm_ord['id'], 'admin')

        no_view_ord = await self.shop.create_order(106, 1, 'stars')
        await self.shop.settle_stars(no_view_ord['id'], 106, no_view_ord['amount_stars'], 'chg-noview', paid_at=base + timedelta(minutes=1))

        # User 107 viewed tariff AFTER paid_at -> negative delta ignored, still counted in buyers.
        await self.db.execute(
            """INSERT INTO screen_views(user_id, screen_key, tariff_id, first_viewed_at, last_viewed_at, views_count)
               VALUES(107, 'tariff', 1, ?, ?, 1)""",
            ((base + timedelta(hours=5)).isoformat(timespec='seconds'), (base + timedelta(hours=5)).isoformat(timespec='seconds')),
        )
        after_ord = await self.shop.create_order(107, 1, 'stars')
        await self.shop.settle_stars(after_ord['id'], 107, after_ord['amount_stars'], 'chg-after', paid_at=base + timedelta(minutes=2))

        rows = await tariff_views_report(self.db, None)
        t1 = next(r for r in rows if r['tariff_id'] == 1)
        self.assertEqual(t1['time_samples'], 3)
        self.assertEqual(t1['median_buy_sec'], 600)
        self.assertEqual(t1['avg_buy_sec'], 86700)
        self.assertEqual(t1['start_time_samples'], 3)
        self.assertEqual(t1['start_median_sec'], 7800)
        self.assertEqual((t1['fast_15m'], t1['mid_3h'], t1['slow_3h']), (2, 0, 1))
        # Buyers: 101, 102, 103, 106, 107 (5 buyers; 104 refunded & 105 admin excluded). Sales: 6 (incl. 101 renewal).
        self.assertEqual(t1['buyers'], 5)
        self.assertEqual(t1['sales'], 6)
        # Viewed buyers <= viewers (106 has no view -> viewed_buyers = 4, viewers = 4).
        self.assertEqual(t1['viewers'], 4)
        self.assertEqual(t1['viewed_buyers'], 4)
        self.assertLessEqual(t1['viewed_buyers'], t1['viewers'])
        self.assertEqual(_fmt_duration_short(t1['median_buy_sec']), '10 мин')
        self.assertEqual(_fmt_duration_short(t1['avg_buy_sec']), '1 д')

        # Renewal alone in 7d window must NOT create a time-to-purchase sample.
        t1_7d = next(r for r in await tariff_views_report(self.db, 7) if r['tariff_id'] == 1)
        self.assertEqual((t1_7d['sales'], t1_7d['buyers'], t1_7d['time_samples']), (1, 1, 0))
        self.assertIsNone(t1_7d['median_buy_sec'])

        # Mid bucket (15 min - 3 h) check on tariff 2.
        await self.db.register(108, via_start=True)
        await self.db.execute(
            """INSERT INTO screen_views(user_id, screen_key, tariff_id, first_viewed_at, last_viewed_at, views_count)
               VALUES(108, 'tariff', 2, ?, ?, 1)""",
            (base.isoformat(timespec='seconds'), base.isoformat(timespec='seconds')),
        )
        o2 = await self.shop.create_order(108, 2, '2328')
        await self.shop.set_external(o2['id'], '2328', 'ext-108', 'https://1fin.example/108')
        await self.shop.settle(o2['id'], '2328', external_id='ext-108', paid_at=base + timedelta(minutes=45))
        rows2 = await tariff_views_report(self.db, None)
        t2 = next(r for r in rows2 if r['tariff_id'] == 2)
        self.assertEqual((t2['fast_15m'], t2['mid_3h'], t2['slow_3h']), (0, 1, 0))
        self.assertEqual(t2['median_buy_sec'], 2700)

    async def test_period_source_isolation_cohort_cr_and_rpv(self):
        # User 101 (owner) viewed tariff 1 15 days ago and bought today via direct push -> in 7d: viewers=0, buyers=1, viewed_buyers=0.
        await self.db.register(101, via_start=True)
        await self.db.execute(
            """INSERT INTO screen_views(user_id, screen_key, tariff_id, first_viewed_at, last_viewed_at, views_count)
               VALUES(101, 'tariff', 1, ?, ?, 2)""",
            (in_seconds(-15 * 86400), in_seconds(-15 * 86400)),
        )
        o101 = await self.shop.create_order(101, 1, 'stars')
        await self.shop.settle_stars(o101['id'], 101, o101['amount_stars'], 'chg-push-101')

        t1_7d = next(r for r in await tariff_views_report(self.db, 7) if r['tariff_id'] == 1)
        self.assertEqual(t1_7d['viewers'], 0)
        self.assertEqual(t1_7d['buyers'], 1)
        self.assertEqual(t1_7d['viewed_buyers'], 0)
        self.assertEqual(t1_7d['rpv_rub'], 0.0)
        self.assertEqual(t1_7d['rpv_stars'], 0.0)

        # User 202 (owner) views tariff 1 & buys with RUB; User 303 (partner) views tariff 1 & 2, buys tariff 2 with Stars.
        await self.db.register(202, via_start=True)
        await self.db.register(303, via_start=True)
        await self.db.register(500, via_start=True)
        await self.db.execute(
            "INSERT INTO partners(user_id, project_name, contact, share_pct, status, created_at) VALUES(500, 'P1', '@p1', 80, 'active', ?)",
            (now(),),
        )
        await self.db.execute("UPDATE users SET source_kind='partner', source_partner_id=500, source_locked_until=? WHERE user_id=303",
                              (in_seconds(30 * 86400),))

        await record_screen_view(self.db, 202, 'tariff', 1)
        await record_screen_view(self.db, 202, 'catalog', 0)
        await record_screen_view(self.db, 303, 'tariff', 1)
        await record_screen_view(self.db, 303, 'tariff', 2)
        await record_screen_view(self.db, 303, 'info', 0)

        o202 = await self.shop.create_order(202, 1, '2328')
        await self.shop.set_external(o202['id'], '2328', 'ext-202', 'https://1fin.example/202')
        await self.shop.settle(o202['id'], '2328', external_id='ext-202')

        o303 = await self.shop.create_order(303, 2, 'stars')
        await self.shop.settle_stars(o303['id'], 303, o303['amount_stars'], 'chg-303')

        owner_sum = await screen_views_summary(self.db, 7, source='owner')
        partner_sum = await screen_views_summary(self.db, 7, source='partner')
        self.assertEqual(owner_sum['screens']['catalog']['users'], 1)
        self.assertEqual(owner_sum['screens']['info']['users'], 0)
        self.assertEqual(partner_sum['screens']['info']['users'], 1)
        self.assertEqual(partner_sum['screens']['catalog']['users'], 0)
        self.assertEqual(partner_sum['micro_funnel']['buyers'], 1)

        owner_t1 = next(r for r in await tariff_views_report(self.db, 7, source='owner') if r['tariff_id'] == 1)
        self.assertEqual(owner_t1['viewers'], 1)
        self.assertEqual(owner_t1['rub'], o202['amount_rub'])
        self.assertEqual(owner_t1['stars'], o101['amount_stars'])
        self.assertEqual(owner_t1['rpv_rub'], round(o202['amount_rub'] / 1, 1))
        self.assertEqual(owner_t1['rpv_stars'], round(o101['amount_stars'] / 1, 1))

        partner_t2 = next(r for r in await tariff_views_report(self.db, 7, source='partner') if r['tariff_id'] == 2)
        self.assertEqual(partner_t2['viewers'], 1)
        self.assertEqual(partner_t2['viewed_buyers'], 1)
        self.assertEqual(partner_t2['rpv_stars'], float(o303['amount_stars']))

    async def test_transitions_upgrades_lift_premium_and_payment_funnel(self):
        # Set up premium and regular users.
        await self.db.register(101, 'alice', 'Alice', via_start=True, is_premium=True)
        await self.db.register(202, 'bob', 'Bob', via_start=True, is_premium=False)
        await self.db.register(303, 'carol', 'Carol', via_start=True, is_premium=False)

        # User 101 (Premium): views tariff 1 first, then tariff 5 + preview:5 + reviews, buys tariff 5 (decoy flow!).
        await self.db.execute(
            "INSERT INTO screen_views VALUES(101, 'tariff', 1, ?, ?, 1)",
            (in_seconds(-3600), in_seconds(-3600)),
        )
        await self.db.execute(
            "INSERT INTO screen_views VALUES(101, 'tariff', 5, ?, ?, 2)",
            (in_seconds(-1800), in_seconds(-1200)),
        )
        await record_screen_view(self.db, 101, 'preview', 5)
        await record_screen_view(self.db, 101, 'reviews', 0)
        o101 = await self.shop.create_order(101, 5, 'stars')
        await self.db.execute("UPDATE orders SET checkout_id='chk-101', checkout_shown_at=? WHERE id=?", (now(), o101['id']))
        await self.shop.settle_stars(o101['id'], 101, o101['amount_stars'], 'chg-101-t5')

        # User 202 (Regular): views tariff 1, buys tariff 1 first, then upgrades to tariff 5 later.
        await self.db.execute(
            "INSERT INTO screen_views VALUES(202, 'tariff', 1, ?, ?, 1)",
            (in_seconds(-7200), in_seconds(-7200)),
        )
        o202_1 = await self.shop.create_order(202, 1, 'cryptopay')
        await self.shop.set_external(o202_1['id'], 'cryptopay', 'cp-202', 'https://t.me/CryptoBot?start=cp202')
        await self.shop.settle(o202_1['id'], 'cryptopay', external_id='cp-202', paid_at=datetime.now(timezone.utc) - timedelta(hours=1))
        o202_up = await self.shop.create_upgrade_order(202, 5, 'stars')
        await self.shop.settle_stars(o202_up['id'], 202, o202_up['amount_stars'], 'chg-202-up')

        # User 303 (Regular): views tariff 1 only, does NOT buy -> tests CR lift & cactuspay failed creation.
        await record_screen_view(self.db, 303, 'tariff', 1)
        await record_screen_view(self.db, 303, 'checkout', 1)
        o303_stars = await self.shop.create_order(303, 1, 'stars')
        await self.db.execute(
            "UPDATE orders SET checkout_shown_at=?, payment_url='https://t.me/$stars303' WHERE id=?",
            (now(), o303_stars['id']),
        )
        o303_cac = await self.shop.create_order(303, 1, 'cactuspay')
        await self.shop.begin_external_invoice(o303_cac['id'], 'cactuspay')
        await self.db.execute("UPDATE orders SET status='expired' WHERE id=?", (o303_cac['id'],))

        # Order created 25h ago, paid 1h ago -> must NOT create >100% CR on days=1.
        await self.db.register(404, via_start=True)
        o404 = await self.shop.create_order(404, 1, 'cryptopay')
        await self.db.execute('UPDATE orders SET created_at=? WHERE id=?', (in_seconds(-25 * 3600), o404['id']))
        await self.shop.set_external(o404['id'], 'cryptopay', 'cp-404', 'https://t.me/CryptoBot?start=cp404')
        await self.shop.settle(o404['id'], 'cryptopay', external_id='cp-404', paid_at=datetime.now(timezone.utc) - timedelta(hours=1))

        insights = await behavior_insights_report(self.db, 7)
        transitions = {(t['from_tariff_id'], t['to_tariff_id']): t for t in insights['transitions']}
        self.assertIn((1, 5), transitions)
        self.assertTrue(transitions[(1, 5)]['is_cross'])
        self.assertEqual(transitions[(1, 5)]['buyers'], 1)
        self.assertEqual(transitions[(1, 5)]['from_total'], 2)  # 101 (1->5) + 202 (1->1)

        upgrades = {(u['first_tariff_id'], u['next_tariff_id']): u for u in insights['upgrade_paths']}
        self.assertIn((1, 5), upgrades)
        self.assertEqual(upgrades[(1, 5)]['buyers'], 1)

        lift = insights['screen_cr_lift']
        self.assertEqual(lift['preview']['viewed_users'], 1)
        self.assertEqual(lift['preview']['viewed_buyers'], 1)
        self.assertEqual(lift['reviews']['viewed_users'], 1)
        self.assertEqual(lift['reviews']['viewed_buyers'], 1)

        prem = insights['premium_split']
        self.assertEqual(prem['premium']['users'], 1)
        self.assertEqual(prem['premium']['buyers'], 1)
        self.assertIsNotNone(prem['premium']['top_tariff_title'])
        self.assertGreaterEqual(prem['regular']['users'], 2)

        t5_deep = await tariff_deep_dive(self.db, 5, 7)
        self.assertEqual(t5_deep['preview_lift'], {'with_users': 1, 'with_buyers': 1, 'without_users': 0, 'without_buyers': 0})
        t1_deep = await tariff_deep_dive(self.db, 1, 7)
        self.assertEqual([x['tariff_id'] for x in t1_deep['also_bought']], [5])
        self.assertEqual(t1_deep['also_bought'][0]['buyers'], 2)  # 101 and 202 viewed tariff 1 and bought tariff 5

        pay_1d = await payment_methods_funnel(self.db, 1)
        self.assertLessEqual(pay_1d['paid_total_users'], pay_1d['checkout_opened_users'])
        self.assertEqual(pay_1d['stars']['checkout_users'], 3)  # 101, 202 (upgrade), 303
        self.assertEqual(pay_1d['stars']['precheckout_users'], 2)  # 101 & 202, NOT 303!
        self.assertEqual(pay_1d['stars']['paid_users'], 2)
        ext_map = {e['provider']: e for e in pay_1d['external']}
        self.assertEqual(ext_map['cactuspay']['clicked_users'], 1)
        self.assertEqual(ext_map['cactuspay']['issued_users'], 0)
        self.assertEqual(ext_map['cactuspay']['failed_creation_users'], 0)  # In progress is not a confirmed rejection.
        self.assertEqual(ext_map['cryptopay']['issued_users'], 1)  # only 202 (404 was created 25h ago)
        self.assertEqual(ext_map['cryptopay']['paid_users'], 1)

    async def test_admin_handlers_render_valid_html_and_respect_telegram_limits(self):
        # Create 7 active tariffs (including special HTML chars) to trigger >1 page in adm:views.
        await self.db.execute("UPDATE tariffs SET title='ONLYFANS <VIP> & STARS' WHERE id=3")
        for idx in range(6, 9):
            await self.db.execute(
                "INSERT OR REPLACE INTO tariffs(id, title, rub, stars, duration_days, active, channel_ids) VALUES(?,?,?,?,0,1,'-100111')",
                (idx, f'Pack #{idx} <A&B>', 500 + idx, 250 + idx),
            )
        await self.db.register(101, 'alice', 'Alice', via_start=True, is_premium=True)
        await record_screen_view(self.db, 101, 'catalog', 0)
        await record_screen_view(self.db, 101, 'tariff', 3)
        await record_screen_view(self.db, 101, 'preview', 3)
        await record_screen_view(self.db, 101, 'checkout', 3)
        o = await self.shop.create_order(101, 3, 'cactuspay')
        await self.shop.begin_external_invoice(o['id'], 'cactuspay')

        def check_rendered(screen_mock, *, check_html: bool = True):
            text = screen_mock.await_args.args[1]
            markup = screen_mock.await_args.kwargs['reply_markup']
            rich_html = screen_mock.await_args.kwargs['rich_html']
            if check_html:
                validate_section_html(text)
            self.assertLess(_utf16_len(text), 4096)
            self.assertTrue(rich_html)
            self.assertNotIn('&lt;b&gt;', rich_html)
            self.assertNotIn('</table><table', rich_html)
            self.assertLessEqual(len(markup.inline_keyboard), 10)
            for row in markup.inline_keyboard:
                self.assertLessEqual(len(row), 8)
                for btn in row:
                    self.assertIsNotNone(btn.callback_data)
                    self.assertTrue(btn.callback_data.startswith('adm:'))
                    self.assertLessEqual(len(btn.callback_data.encode('utf-8')), 64)

        with patch('aurora_bot.handlers_admin.screen', new_callable=AsyncMock) as scr:
            # 1. Main stats entry point includes adm:views button.
            await stats(self.user_call(99, 'adm:stats:7'), self.db, self.shop)
            check_rendered(scr, check_html=False)
            cbs = [b.callback_data for r in scr.await_args.kwargs['reply_markup'].inline_keyboard for b in r]
            self.assertIn('adm:views:7:all:0', cbs)

            # 2. Screen A across pages, sources, periods: no overall "any preview" row, links to per-product preview report.
            for period in ('1', '7', '30', 'all'):
                for source in ('all', 'owner', 'partner'):
                    for page in (0, 1):
                        await views_report(self.user_call(99, f'adm:views:{period}:{source}:{page}'), self.db)
                        check_rendered(scr)
                        rendered_text = scr.await_args.args[1]
                        self.assertNotIn('любой товар', rendered_text)
                        btn_cbs = [b.callback_data for r in scr.await_args.kwargs['reply_markup'].inline_keyboard for b in r]
                        self.assertIn(f'adm:views:preview:{period}:{source}:0', btn_cbs)

            # 2b. Dedicated per-product "What's inside?" report across pages, sources, periods.
            await self.db.execute("UPDATE tariffs SET preview_description='Inside pack 3' WHERE id=3")
            await record_screen_view(self.db, 101, 'preview', 3)
            for period in ('1', '7', '30', 'all'):
                for source in ('all', 'owner', 'partner'):
                    for page in (0, 1):
                        await views_preview_report(self.user_call(99, f'adm:views:preview:{period}:{source}:{page}'), self.db)
                        check_rendered(scr)

            preview_rows = await tariff_preview_views_report(self.db, 7)
            p3 = next(r for r in preview_rows if r['tariff_id'] == 3)
            self.assertEqual(p3['preview_users'], 1)
            self.assertEqual(p3['preview_total_views'], 2)
            self.assertEqual(p3['preview_repeat_users'], 1)
            self.assertEqual(p3['preview_checkout_users'], 1)
            self.assertTrue(p3['has_preview_section'])

            # 3. Screen B (including inactive tariff and missing tariff alert).
            await self.db.execute('UPDATE tariffs SET active=0 WHERE id=2')
            await tariff_views_detail(self.user_call(99, 'adm:views:t:2:7:all'), self.db)
            check_rendered(scr)
            await tariff_views_detail(self.user_call(99, 'adm:views:t:3:all:all'), self.db)
            check_rendered(scr)
            missing_call = self.user_call(99, 'adm:views:t:999999:7:all')
            await tariff_views_detail(missing_call, self.db)
            missing_call.answer.assert_awaited_once_with('Товар не найден.', show_alert=True)

            # 4. Screen C & Screen D across periods and sources.
            for period in ('7', 'all'):
                for source in ('all', 'owner', 'partner'):
                    await views_behavior_report(self.user_call(99, f'adm:views:flow:{period}:{source}'), self.db)
                    check_rendered(scr)
                    flow_text = scr.await_args.args[1]
                    self.assertNotIn('Влияние общих экранов на покупку (среди смотревших товары)</b>\n📖 «Что внутри?»', flow_text)
                    flow_cbs = [b.callback_data for r in scr.await_args.kwargs['reply_markup'].inline_keyboard for b in r]
                    self.assertIn(f'adm:views:preview:{period}:{source}:0', flow_cbs)
                    await views_payments_report(self.user_call(99, f'adm:views:pay:{period}:{source}'), self.db)
                    check_rendered(scr)

            # 5. Empty state (no active tariffs, no views) renders cleanly on all 5 screens.
            await self.db.execute('DELETE FROM screen_views')
            await self.db.execute('DELETE FROM orders')
            await self.db.execute('UPDATE tariffs SET active=0')
            await views_report(self.user_call(99, 'adm:views:7:all:0'), self.db)
            check_rendered(scr)
            await views_preview_report(self.user_call(99, 'adm:views:preview:7:all:0'), self.db)
            check_rendered(scr)
            await views_behavior_report(self.user_call(99, 'adm:views:flow:7:all'), self.db)
            check_rendered(scr)
            await views_payments_report(self.user_call(99, 'adm:views:pay:7:all'), self.db)
            check_rendered(scr)

    async def test_dispatcher_routes_new_admin_screens_and_blocks_non_admins(self):
        from aiogram import Bot, Dispatcher
        from aiogram.client.session.base import BaseSession
        from aiogram.types import Chat, Message as TgMessage, Update, User
        from aurora_bot import handlers_admin as admin
        from aurora_bot import handlers_user as public
        from aurora_bot.access import AccessManager
        from aurora_bot.payments import Payments

        class MockSession(BaseSession):
            def __init__(self):
                super().__init__()
                self.calls = []

            async def make_request(self, bot, method, timeout=None):
                self.calls.append(method.__api_method__)
                if method.__api_method__ == 'sendRichMessage':
                    from aiogram.exceptions import TelegramBadRequest
                    raise TelegramBadRequest(method=method, message='unsupported')
                return True

            async def stream_content(self, *args, **kwargs):
                if False:
                    yield b''

            async def close(self):
                return None

        session = MockSession()
        bot = Bot('123:mock', session=session)
        cfg = Config('123:mock', frozenset({99}))
        dp = Dispatcher(db=self.db, shop=self.shop, access=AccessManager(self.db, self.shop),
                        config=cfg, payments=Payments(cfg, self.shop))
        routers = (admin.router, public.router)
        saved = [(r, r.parent_router, r.parent_router.sub_routers.index(r) if r.parent_router else None) for r in routers]
        for r, parent, _ in saved:
            if parent:
                parent.sub_routers.remove(r)
            r._parent_router = None
            dp.include_router(r)
        try:
            async def click(uid: int, data: str):
                bot_user = User(id=123, is_bot=True, first_name='Bot')
                msg = TgMessage(message_id=1, date=datetime.now(timezone.utc),
                                chat=Chat(id=uid, type='private'), from_user=bot_user, text='stub')
                upd = Update(update_id=1, callback_query={
                    'id': 'q1',
                    'from': {'id': uid, 'is_bot': False, 'first_name': 'U'},
                    'chat_instance': 'ci',
                    'message': msg,
                    'data': data,
                })
                await dp.feed_update(bot, upd)

            for route in ('adm:views:7:all:0', 'adm:views:preview:7:all:0', 'adm:views:t:1:7:all',
                          'adm:views:flow:7:all', 'adm:views:pay:7:all',
                          'adm:users', 'adm:users:greeting:0', 'adm:users:direct:0'):
                session.calls.clear()
                await click(101, route)
                self.assertEqual(session.calls, [])
                await click(99, route)
                self.assertIn('sendMessage', session.calls)
        finally:
            for r, _, _ in saved:
                if r in dp.sub_routers:
                    dp.sub_routers.remove(r)
                r._parent_router = None
            for r, parent, idx in saved:
                if parent:
                    r._parent_router = parent
                    parent.sub_routers.insert(idx, r)
            await dp.fsm.close()
            await bot.session.close()

    async def test_user_list_shows_total_greeting_and_direct_launch_counts(self):
        # 0. Empty state renders cleanly.
        self.assertEqual(await users_origin_summary(self.db), {'total': 0, 'from_greetings': 0, 'direct': 0, 'whales': 0})
        with patch('aurora_bot.handlers_admin.screen', new_callable=AsyncMock) as scr:
            await user_list(self.user_call(99, 'adm:users'), self.db)
            validate_section_html(scr.await_args.args[1])
            self.assertIn('Всего в базе: <b>0</b>', scr.await_args.args[1])

        now_ts = int(datetime.now(timezone.utc).timestamp())
        # 1. Users 101 & 102 came from greetings (delivered before /start).
        for uid in (101, 102):
            await self.db.execute(
                """INSERT INTO greeting_events(id, chat_id, user_id, requested_at, sent_at, bot_started_at)
                   VALUES(?, -1001, ?, ?, ?, ?)""",
                (f'ev-{uid}', uid, now_ts - 60, in_seconds(-50), now()),
            )
            await self.db.register(uid, f'g{uid}', f'Greet {uid}', via_start=True)

        # 2. User 201 started bot first, then joined a welcome channel days later -> must count as direct launch!
        old_start = in_seconds(-5 * 86400)
        await self.db.register(201, 'direct_later', 'Direct Later', via_start=True)
        await self.db.execute('UPDATE users SET created_at=?, first_start_at=? WHERE user_id=201', (old_start, old_start))
        await self.db.execute(
            """INSERT INTO greeting_events(id, chat_id, user_id, requested_at, sent_at, bot_started_at)
               VALUES('ev-201-later', -1001, 201, ?, ?, ?)""",
            (now_ts - 10, now(), now()),
        )

        # 3. User 202 had an unsent/failed greeting request before /start -> must count as direct launch.
        await self.db.execute(
            "INSERT INTO greeting_events(id, chat_id, user_id, requested_at) VALUES('ev-202-fail', -1001, 202, ?)",
            (now_ts - 60,),
        )
        await self.db.register(202, 'direct_fail', 'Direct Fail', via_start=True)

        # 4. Users 203..205 started bot directly without any greeting (also triggers pagination > 5).
        for uid in (203, 204, 205):
            await self.db.register(uid, f'd{uid}', f'Direct {uid}', via_start=True)

        # Make 101 and 201 paying whales.
        for uid in (101, 201):
            o = await self.shop.create_order(uid, 1, 'stars')
            await self.shop.settle_stars(o['id'], uid, o['amount_stars'], f'chg-ul-{uid}')

        self.assertEqual(
            await users_origin_summary(self.db),
            {'total': 7, 'from_greetings': 2, 'direct': 5, 'whales': 2},
        )

        with patch('aurora_bot.handlers_admin.screen', new_callable=AsyncMock) as scr:
            # Recent page 0 and page 1 stay within <=10 rich_markup button rows.
            for data in ('adm:users', 'adm:users:recent:1'):
                await user_list(self.user_call(99, data), self.db)
                text = scr.await_args.args[1]
                rich = scr.await_args.kwargs['rich_html']
                rm = scr.await_args.kwargs['rich_markup']
                validate_section_html(text)
                self.assertIn('Всего в базе: <b>7</b>', text)
                self.assertIn('👋 С приветствий: <b>2</b> (28,6%)', text)
                self.assertIn('🚀 С запуска бота: <b>5</b> (71,4%)', text)
                self.assertNotIn('&lt;b&gt;', rich)
                self.assertLessEqual(len(rm.inline_keyboard), 10)

            # Greeting filter lists strictly 101 & 102.
            await user_list(self.user_call(99, 'adm:users:greeting:0'), self.db)
            g_cbs = {b.callback_data for r in scr.await_args.kwargs['reply_markup'].inline_keyboard
                     for b in r if b.callback_data and b.callback_data.startswith('adm:user:')}
            self.assertEqual(g_cbs, {'adm:user:101', 'adm:user:102'})

            # Direct launch filter lists strictly 201..205.
            await user_list(self.user_call(99, 'adm:users:direct:0'), self.db)
            d_cbs = {b.callback_data for r in scr.await_args.kwargs['reply_markup'].inline_keyboard
                     for b in r if b.callback_data and b.callback_data.startswith('adm:user:')}
            self.assertEqual(d_cbs, {f'adm:user:{uid}' for uid in (201, 202, 203, 204, 205)})

            # Whales filter displays whales count and keeps 101 & 201.
            await user_list(self.user_call(99, 'adm:users:whales:0'), self.db)
            w_cbs = {b.callback_data for r in scr.await_args.kwargs['reply_markup'].inline_keyboard
                     for b in r if b.callback_data and b.callback_data.startswith('adm:user:')}
            self.assertEqual(w_cbs, {'adm:user:101', 'adm:user:201'})
            self.assertIn('Топ покупателей по LTV (2)', scr.await_args.args[1])

            # Individual user cards display exact origin.
            await user_card(self.user_call(99, 'adm:user:101'), self.db)
            self.assertIn('Вход в бота · <b>👋 С приветствий</b>', scr.await_args.args[1])
            await user_card(self.user_call(99, 'adm:user:201'), self.db)
            self.assertIn('Вход в бота · <b>🚀 С запуска бота</b>', scr.await_args.args[1])


if __name__ == '__main__':
    unittest.main()
