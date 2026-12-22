"""Unit and integration tests for CBR FX sync and accurate Stars/RUB earnings math."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aurora_bot.analytics import audience_health_summary, campaign_summary
from aurora_bot.config import Config
from aurora_bot.db import DEFAULT_SETTINGS, Database, now, partner_settings
from aurora_bot.fx import parse_cbr_json, parse_cbr_xml, sync_cbr_usd_rub
from aurora_bot.handlers_admin import campaign_report, stats, stats_finance_fx_sync, stats_finance_menu
from aurora_bot.handlers_admin_partners import partner_fx_sync, partner_setting_save, partner_settings_screen
from aurora_bot.handlers_admin_stars import stars_analytics_all, stars_analytics_one
from aurora_bot.service import Shop
from aurora_bot.stars_analytics import receiver_metrics
from aurora_bot.stars_receivers import StarsReceivers
from aurora_bot.ui import validate_section_html


def _call(uid: int, data: str):
    return NS(
        from_user=NS(id=uid, username=f'u{uid}', full_name=f'User {uid}'),
        data=data,
        answer=AsyncMock(),
        message=NS(chat=NS(id=uid, type='private')),
    )


def _check_rich(tc: IsolatedAsyncioTestCase, rich_html: str, markup=None):
    tc.assertNotIn('</table><table', rich_html)
    tc.assertNotIn('&lt;b&gt;', rich_html)
    if markup is not None:
        tc.assertLessEqual(len(markup.inline_keyboard), 10)
        for row in markup.inline_keyboard:
            tc.assertLessEqual(len(row), 8)


class FxAndEarningsTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        td = self.enterContext(TemporaryDirectory())
        self.db_path = str(Path(td) / 'fx.sqlite3')
        self.db = Database(self.db_path)
        await self.db.init()
        self.shop = Shop(self.db)
        self.shop.external_providers.update({'cactuspay'})
        self.config = Config('100001:AAHtestMainTokenValueForFxTests123', frozenset({99}), db_path=self.db_path)
        self.receivers = StarsReceivers(self.config, self.db, self.shop)
        await self.db.execute("UPDATE tariffs SET channel_ids='-100199' WHERE id IN (1,2)")

    async def asyncTearDown(self):
        await self.receivers.close()

    def test_cbr_parsers_xml_and_json(self):
        sample_xml = (
            '<?xml version="1.0" encoding="windows-1251"?>'
            '<ValCurs Date="22.12.2026"><Valute ID="R01235"><NumCode>840</NumCode>'
            '<CharCode>USD</CharCode><Nominal>1</Nominal><Value>83,2114</Value></Valute></ValCurs>'
        ).encode('windows-1251')
        self.assertEqual(parse_cbr_xml(sample_xml), 83.21)

        nominal_xml = (
            '<ValCurs><Valute ID="R01235"><CharCode>USD</CharCode>'
            '<Nominal>10</Nominal><Value>832,50</Value></Valute></ValCurs>'
        ).encode('utf-8')
        self.assertEqual(parse_cbr_xml(nominal_xml), 83.25)
        self.assertIsNone(parse_cbr_xml(b'<broken'))
        self.assertIsNone(parse_cbr_xml(b'<ValCurs></ValCurs>'))
        self.assertIsNone(parse_cbr_xml(b'<ValCurs><Valute ID="R01235"><Nominal>1</Nominal><Value>1,50</Value></Valute></ValCurs>'))

        self.assertEqual(parse_cbr_json({'Valute': {'USD': {'Nominal': 1, 'Value': 83.4458}}}), 83.45)
        self.assertIsNone(parse_cbr_json({'Valute': {'EUR': {'Value': 90.0}}}))
        self.assertIsNone(parse_cbr_json('not-a-dict'))

    async def test_sync_cbr_auto_ttl_manual_lock_force_and_failure(self):
        await self.db.set_setting('partner_usd_rub', '90')
        fetch = AsyncMock(return_value=83.21)
        ok, rate, reason = await sync_cbr_usd_rub(self.db, fetcher=fetch)
        self.assertEqual((ok, rate, reason), (True, 83.21, 'cbr'))
        cfg = await partner_settings(self.db)
        self.assertEqual(cfg['partner_usd_rub'], '83.21')
        self.assertEqual(cfg['partner_usd_rub_mode'], 'auto')
        self.assertEqual(cfg['partner_usd_rub_source'], 'cbr')
        self.assertTrue(cfg['partner_usd_rub_updated_at'])

        # Fresh TTL skips fetch.
        ok, rate, reason = await sync_cbr_usd_rub(self.db, fetcher=fetch)
        self.assertEqual((ok, rate, reason), (False, None, 'fresh'))
        self.assertEqual(fetch.await_count, 1)

        # Manual setting via admin locks out auto-sync.
        state = NS(get_data=AsyncMock(return_value={'key': 'partner_usd_rub'}), clear=AsyncMock())
        msg = NS(text='79.5', from_user=NS(id=99), chat=NS(id=99, type='private'), answer=AsyncMock())
        with patch('aurora_bot.handlers_admin_partners.screen', new_callable=AsyncMock):
            await partner_setting_save(msg, state, self.db)
        cfg = await partner_settings(self.db)
        self.assertEqual((cfg['partner_usd_rub'], cfg['partner_usd_rub_mode'], cfg['partner_usd_rub_source']), ('79.5', 'manual', 'manual'))
        ok, rate, reason = await sync_cbr_usd_rub(self.db, ttl_seconds=0, fetcher=fetch)
        self.assertEqual((ok, rate, reason), (False, None, 'manual'))

        # Force sync refreshes and restores auto mode.
        ok, rate, reason = await sync_cbr_usd_rub(self.db, force=True, fetcher=AsyncMock(return_value=84.1))
        self.assertEqual((ok, rate, reason), (True, 84.1, 'cbr'))
        self.assertEqual((await partner_settings(self.db))['partner_usd_rub_mode'], 'auto')

        # Reset '-' returns default rate and auto mode.
        msg_reset = NS(text='-', from_user=NS(id=99), chat=NS(id=99, type='private'), answer=AsyncMock())
        with patch('aurora_bot.handlers_admin_partners.screen', new_callable=AsyncMock):
            await partner_setting_save(msg_reset, state, self.db)
        cfg = await partner_settings(self.db)
        self.assertEqual((cfg['partner_usd_rub'], cfg['partner_usd_rub_mode']), (DEFAULT_SETTINGS['partner_usd_rub'], 'auto'))

        # Failed fetch leaves existing rate untouched.
        ok, rate, reason = await sync_cbr_usd_rub(self.db, force=True, fetcher=AsyncMock(return_value=None))
        self.assertEqual((ok, rate, reason), (False, None, 'unavailable'))
        self.assertEqual((await partner_settings(self.db))['partner_usd_rub'], DEFAULT_SETTINGS['partner_usd_rub'])

    async def test_stars_abandoner_campaign_net_and_receiver_metrics_math(self):
        self.assertEqual(DEFAULT_SETTINGS['partner_usd_rub'], '83.21')
        await self.db.register(101, 'u101', 'Buyer', via_start=True)
        await self.db.register(102, 'u102', 'Abandoner', via_start=True)

        # Stars-only abandoner: tariff rub=747, amount_stars=480 -> ~519 ₽ (NOT 747 ₽!).
        o_ab = await self.shop.create_order(102, 1, 'stars')
        await self.db.execute("UPDATE orders SET status='expired', amount_rub=747, amount_stars=480 WHERE id=?", (o_ab['id'],))
        health = await audience_health_summary(self.db, None)
        self.assertEqual(health['abandoners_rub'], round(480 * 0.013 * 83.21))

        # Stars paid order (8425 ⭐) -> approx_usd = 109.53, approx_rub = 9113.58 at 83.21 ₽/$.
        o_st = await self.shop.create_order(101, 1, 'stars')
        await self.db.execute("UPDATE orders SET status='paid', paid_at=?, amount_stars=8425, amount_rub=13580 WHERE id=?", (now(), o_st['id']))
        rm = await receiver_metrics(self.db, 0, days=7)
        self.assertEqual(rm['approx_usd'], round(8425 * 0.013, 2))
        self.assertEqual(rm['approx_rub'], round(8425 * 0.013 * 83.21, 2))
        self.assertAlmostEqual(rm['star_rub'], round(0.013 * 83.21, 4), places=4)

        # Campaign summary computes rub_net (1000 ₽ CactusPay @ 14% fee -> 860 ₽, not 1000 ₽).
        tid = await self.db.atomic(
            lambda con: con.execute(
                "INSERT INTO campaign_touches(user_id,campaign,prepared_at,sent_at,clicked_at) VALUES(101,'cart',?,?,?)",
                (now(), now(), now()),
            ).lastrowid
        )
        o_cp = await self.shop.create_order(101, 2, 'cactuspay')
        await self.db.execute(
            "UPDATE orders SET status='paid', paid_at=?, amount_rub=1000, net_rub=0 WHERE id=?",
            (now(), o_cp['id']),
        )
        await self.db.execute(
            'INSERT INTO campaign_orders(order_id,touch_id,clicked_at) VALUES(?,?,?)',
            (o_cp['id'], tid, now()),
        )
        [camp] = await campaign_summary(self.db, 7)
        self.assertEqual(camp['rub'], 1000)
        self.assertEqual(camp['rub_net'], 860.0)

        with patch('aurora_bot.handlers_admin.screen', new_callable=AsyncMock) as scr:
            await campaign_report(_call(99, 'adm:campaigns:7'), self.db)
            self.assertIn('~86 000 ₽', scr.await_args.args[1])

    async def test_finance_partner_and_stars_screens_show_fx_controls_and_fit_limits(self):
        with patch('aurora_bot.handlers_admin.screen', new_callable=AsyncMock) as adm_scr, \
             patch('aurora_bot.handlers_admin.sync_cbr_usd_rub', new=AsyncMock(return_value=(True, 83.21, 'cbr'))):
            await stats_finance_menu(_call(99, 'adm:statsfin:7:all'), self.db)
            text = adm_scr.await_args.args[1]
            self.assertIn('83.21', text)
            self.assertIn('adm:fxsync:7:all', str(adm_scr.await_args.kwargs['reply_markup']))
            self.assertIn('adm:prt:cfg:partner_usd_rub', str(adm_scr.await_args.kwargs['reply_markup']))
            validate_section_html(text)
            _check_rich(self, adm_scr.await_args.kwargs['rich_html'], adm_scr.await_args.kwargs['reply_markup'])

            await stats_finance_fx_sync(_call(99, 'adm:fxsync:7:all'), self.db)
            self.assertIn('Курс обновлён по ЦБ РФ', adm_scr.await_args.args[1])

            await stats(_call(99, 'adm:stats:7:partner'), self.db, self.shop)
            self.assertIn('≈ Эквивалент с учётом ⭐', adm_scr.await_args.args[1])
            self.assertIn('1 ⭐ ≈', adm_scr.await_args.args[1])

        with patch('aurora_bot.handlers_admin_partners.screen', new_callable=AsyncMock) as prt_scr, \
             patch('aurora_bot.handlers_admin_partners.sync_cbr_usd_rub', new=AsyncMock(return_value=(True, 83.21, 'cbr'))):
            await partner_settings_screen(_call(99, 'adm:prt:settings'), self.db)
            self.assertIn('adm:prt:fxsync', str(prt_scr.await_args.kwargs['reply_markup']))
            validate_section_html(prt_scr.await_args.args[1])
            _check_rich(self, prt_scr.await_args.kwargs['rich_html'], prt_scr.await_args.kwargs['reply_markup'])

            await partner_fx_sync(_call(99, 'adm:prt:fxsync'), self.db)
            self.assertIn('Курс USD обновлён по ЦБ РФ', prt_scr.await_args.args[1])

        with patch('aurora_bot.handlers_admin_stars.screen', new_callable=AsyncMock) as st_scr:
            await stars_analytics_all(_call(99, 'adm:stars:an:7'), self.db, self.receivers)
            self.assertIn('Курс оценки', st_scr.await_args.args[1])
            self.assertIn('$0.013', st_scr.await_args.args[1])
            self.assertIn('Fragment', st_scr.await_args.args[1])
            _check_rich(self, st_scr.await_args.kwargs['rich_html'], st_scr.await_args.kwargs['reply_markup'])

            await stars_analytics_one(_call(99, 'adm:stars:anb:0:7'), self.db, self.receivers)
            self.assertIn('Курс оценки', st_scr.await_args.args[1])
            self.assertIn('($0.00)', st_scr.await_args.args[1])
            _check_rich(self, st_scr.await_args.kwargs['rich_html'], st_scr.await_args.kwargs['reply_markup'])
