import asyncio
import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from aurora_bot.alerts import dispatch_cold_start_nudges
from aurora_bot.analytics import claim_marketing_touch
from aurora_bot.db import Database, in_seconds
from aurora_bot.pushes import dispatch_promo_expiry_reminders, dispatch_promo_pushes, dispatch_winback_pushes
from aurora_bot.service import Shop
from aurora_bot.workers import dispatch_marketing


class TestPremiumSegmentation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(f'{directory.name}/test.sqlite3')
        await self.db.init()
        self.shop = Shop(self.db)
        self.bot = NS(send_message=AsyncMock(return_value=NS(message_id=1)))
        await self.db.execute("UPDATE tariffs SET channel_ids='-100123' WHERE id IN (1, 3, 5)")
        await self.db.execute('UPDATE tariffs SET rub=600, stars=300, duration_days=3 WHERE id=1')
        await self.db.execute('UPDATE tariffs SET rub=400, stars=200, duration_days=30 WHERE id=3')
        await self.db.register(101, 'bob', 'Bob', via_start=True, is_premium=False)
        await self.db.register(202, 'alice', 'Alice', via_start=True, is_premium=True)
        await self.db.execute('UPDATE users SET first_start_at=?', (in_seconds(-1500),))

    async def test_segmentation_flow(self):
        self.assertEqual((await self.shop.profile(101))['is_premium'], 0)
        self.assertEqual((await self.shop.profile(202))['is_premium'], 1)

        self.assertEqual(await dispatch_cold_start_nudges(self.bot, self.db, self.shop), 2)
        messages = {call.args[0]: call.args[1] for call in self.bot.send_message.call_args_list}
        self.assertIn('рекомендуем полный доступ ко всей базе', messages[202])
        self.assertIn('Не определился с разделом?', messages[101])
        ordinary_markup = self.bot.send_message.call_args_list[0].kwargs['reply_markup']
        self.assertEqual([row[0].callback_data.split(':', 2)[2] for row in ordinary_markup.inline_keyboard],
                         ['tariff:5', 'tariff:1', 'catalog'])
        markup = self.bot.send_message.call_args.kwargs['reply_markup']
        self.assertRegex(markup.inline_keyboard[0][0].callback_data, r'^d:\d+:tariff:5$')

        await self.db.set_setting('promo_push_enabled', '1')
        self.assertEqual(await dispatch_promo_pushes(self.bot, self.db, self.shop), 0)
        aged = in_seconds(-7260)
        await self.db.execute("UPDATE campaign_touches SET sent_at=?,prepared_at=? WHERE campaign='cold_nudge'", (aged, aged))
        await self.db.execute('UPDATE users SET first_start_at=?', (in_seconds(-4 * 3600),))

        self.assertEqual(await dispatch_promo_pushes(self.bot, self.db, self.shop), 1)
        self.assertEqual(self.bot.send_message.call_args.args[0], 101)
        self.assertIn('-20%', self.bot.send_message.call_args.args[1])
        bob = await self.shop.profile(101)
        self.assertEqual(bob['cold_nudge_sent'], 1)

        await self.db.set_setting('promo_push_premium_discount', '13%')
        await self.db.set_setting('promo_push_premium_text', '<b>Premium для {name} · {discount} ₽</b>')
        await self.db.execute('UPDATE users SET first_start_at=? WHERE user_id=202', (in_seconds(-90000),))
        self.assertEqual(await dispatch_promo_pushes(self.bot, self.db, self.shop), 1)
        self.assertEqual(self.bot.send_message.call_args.args[0], 202)
        self.assertIn('Premium для Alice · 13%', self.bot.send_message.call_args.args[1])
        self.assertNotIn('13% ₽', self.bot.send_message.call_args.args[1])

        await self.db.execute('UPDATE users SET promo_push_sent_at=? WHERE user_id=101', (in_seconds(-7200),))
        await self.db.execute('UPDATE promos SET expires_at=? WHERE code=?', (in_seconds(1800), bob['promo_push_code']))
        await self.db.execute("UPDATE campaign_touches SET sent_at=? WHERE user_id=101 AND campaign='promo'", (aged,))
        self.assertEqual(await dispatch_promo_expiry_reminders(self.bot, self.db, self.shop), 1)
        self.assertEqual(self.bot.send_message.call_args.args[0], 101)

        await self.db.execute('UPDATE promos SET expires_at=? WHERE code=?', (in_seconds(-60), bob['promo_push_code']))
        await self.db.execute('UPDATE users SET promo_push_sent_at=? WHERE user_id=101', (in_seconds(-104400),))
        await self.db.execute("UPDATE campaign_touches SET sent_at=? WHERE user_id=101 AND campaign='promo_exp'", (aged,))
        await self.db.set_setting('winback_push_enabled', '0')
        self.assertEqual(await dispatch_winback_pushes(self.bot, self.db, self.shop), 0)
        await self.db.set_setting('winback_push_enabled', '1')
        self.assertEqual(await dispatch_winback_pushes(self.bot, self.db, self.shop), 1)
        markup = self.bot.send_message.call_args.kwargs['reply_markup']
        callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
        self.assertTrue(any(':claim_pay:3:' in callback for callback in callbacks))
        self.assertFalse(any(':claim_pay:1:' in callback for callback in callbacks))
        self.assertEqual(await dispatch_winback_pushes(self.bot, self.db, self.shop), 0)

    async def test_cold_nudge_precedes_promo_for_both_segments(self):
        await self.db.set_setting('promo_push_enabled', '1')
        await self.db.set_setting('cold_nudge_enabled', '0')
        self.assertEqual(await dispatch_cold_start_nudges(self.bot, self.db, self.shop), 0)
        await self.db.set_setting('cold_nudge_enabled', '1')
        await dispatch_marketing(self.bot, self.db, self.shop)
        rows = await self.db.read('SELECT user_id,campaign FROM campaign_touches ORDER BY id', many=True)
        self.assertEqual([(row['user_id'], row['campaign']) for row in rows], [(101, 'cold_nudge'), (202, 'cold_nudge')])

    async def test_recent_view_defers_due_promo_until_common_cooldown_passes(self):
        await self.db.set_setting('promo_push_enabled', '1')
        await self.db.execute(
            'UPDATE users SET first_start_at=?, last_viewed_tariff_id=3,last_viewed_at=? WHERE user_id=101',
            (in_seconds(-4 * 3600), in_seconds(-20 * 60)),
        )
        await self.db.execute('UPDATE users SET first_start_at=? WHERE user_id=202', (in_seconds(-5 * 86400),))
        await dispatch_marketing(self.bot, self.db, self.shop)
        self.assertEqual(self.bot.send_message.await_count, 1)
        user = await self.shop.profile(101)
        self.assertEqual((user['view_reminder_sent'], user['promo_push_sent']), (1, 0))
        await self.db.execute("UPDATE campaign_touches SET sent_at=? WHERE campaign='view'", (in_seconds(-44 * 60),))
        self.assertEqual(await dispatch_promo_pushes(self.bot, self.db, self.shop), 0)
        await self.db.execute("UPDATE campaign_touches SET sent_at=? WHERE campaign='view'", (in_seconds(-46 * 60),))
        self.assertEqual(await dispatch_promo_pushes(self.bot, self.db, self.shop), 1)
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_concurrent_marketing_claims_cannot_reserve_two_touches(self):
        second_connection = Database(self.db.path)
        claims = await asyncio.gather(
            claim_marketing_touch(self.db, 101, 'view'),
            claim_marketing_touch(second_connection, 101, 'review'),
        )
        self.assertEqual(sum(touch is not None for touch in claims), 1)
        self.assertEqual((await self.db.read('SELECT COUNT(*) AS n FROM campaign_touches'))['n'], 1)
