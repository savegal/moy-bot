import unittest
from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage
from aiogram.types import Chat, ChatJoinRequest, User

from aurora_bot.db import Database, now
from aurora_bot.greetings import WelcomeDelivery, greet_request, retry_welcome_approvals


class WelcomeDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(f'{directory.name}/bot.sqlite3')
        await self.db.init()
        await self.db.set_setting('greeting_enabled', '1')
        await self.db.set_setting('greeting_auto_new', '1')
        self.delivery = WelcomeDelivery()
        self.request = ChatJoinRequest(chat=Chat(id=-100987, type='channel', title='Welcome channel'),
                                       from_user=User(id=101, first_name='User', is_bot=False),
                                       user_chat_id=123456789012, date=datetime.now(timezone.utc))
        self.bot = SimpleNamespace(me=AsyncMock(return_value=SimpleNamespace(username='test_bot')),
                                   send_message=AsyncMock(return_value=True),
                                   approve_chat_join_request=AsyncMock(return_value=True))

    async def enqueue(self, update_id):
        await greet_request(self.bot, self.db, self.request, update_id=update_id, delivery=self.delivery)

    async def test_persistent_retry_and_deduplication(self):
        await self.enqueue(1001)
        await self.enqueue(1001)
        self.bot.send_message.assert_not_awaited()
        self.bot.send_message.side_effect = TelegramRetryAfter(SendMessage(chat_id=101, text='test'), 'slow down', 1)
        self.assertEqual(await self.delivery.process_batch(self.bot, self.db), 1)
        self.assertEqual(await self.delivery.process_batch(self.bot, self.db), 0)
        queued = await self.db.read('SELECT retry_at FROM welcome_deliveries')
        self.assertGreater(queued['retry_at'], time())
        self.assertIsNone((await self.db.read('SELECT sent_at FROM greeting_events'))['sent_at'])

        await self.db.init()
        await self.db.execute('UPDATE welcome_deliveries SET retry_at=0')
        self.bot.send_message.side_effect = None
        restarted = WelcomeDelivery()
        self.assertEqual(await restarted.process_batch(self.bot, self.db), 1)
        self.assertEqual(self.bot.send_message.await_args.args[0], self.request.user_chat_id)
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertIsNotNone((await self.db.read('SELECT sent_at FROM greeting_events'))['sent_at'])
        await self.enqueue(1001)
        self.assertEqual(await restarted.process_batch(self.bot, self.db), 0)

        await self.enqueue(1002)
        self.assertEqual(await restarted.process_batch(self.bot, self.db), 1)
        self.assertEqual(self.bot.send_message.await_count, 3)
        self.assertEqual((await self.db.read('SELECT COUNT(*) AS n FROM greeting_events'))['n'], 1)

    async def test_queue_checks_current_channel_settings_and_expiry(self):
        await self.enqueue(1001)
        await self.db.set_setting('greeting_enabled', '0')
        self.assertEqual(await self.delivery.process_batch(self.bot, self.db), 1)
        await self.db.set_setting('greeting_enabled', '1')
        await self.enqueue(1002)
        with patch('aurora_bot.greetings.time', return_value=time() + 300):
            self.assertEqual(await self.delivery.process_batch(self.bot, self.db), 1)
        await self.enqueue(1003)
        await self.db.execute('UPDATE tariffs SET channel_ids=? WHERE id=1', (str(self.request.chat.id),))
        self.assertEqual(await self.delivery.process_batch(self.bot, self.db), 1)
        self.bot.send_message.assert_not_awaited()
        self.assertIsNone(await self.db.read('SELECT 1 FROM welcome_deliveries'))

    async def test_auto_approval_waits_for_successful_delivery(self):
        await self.enqueue(1001)
        await self.db.execute('UPDATE welcome_channels SET auto_approve=1')
        await retry_welcome_approvals(self.bot, self.db)
        self.bot.approve_chat_join_request.assert_not_awaited()
        await self.delivery.process_batch(self.bot, self.db)
        await retry_welcome_approvals(self.bot, self.db)
        self.bot.approve_chat_join_request.assert_awaited_once_with(self.request.chat.id, 101, request_timeout=5)

    async def test_timed_query_stays_on_direct_path(self):
        query = self.request.model_copy(update={'query_id': 'timed-query'})
        with patch('aurora_bot.greetings.resolve_join_request', new_callable=AsyncMock) as resolve:
            await greet_request(self.bot, self.db, query, update_id=1001, delivery=self.delivery)
        self.bot.send_message.assert_awaited_once()
        resolve.assert_awaited_once_with(query, 'queue')
        self.assertIsNone(await self.db.read('SELECT 1 FROM welcome_deliveries'))

    async def test_order_channel_lookup_backfills_and_tracks_status_channel_and_deletion(self):
        await self.db.register(101)
        await self.db.execute("""INSERT INTO orders(id,user_id,title,amount_rub,amount_stars,duration_days,
            channels,provider,status,created_at,expires_at) VALUES('order',101,'Test',1,1,30,
            '[-100123]','stars','pending',?,?)""", (now(), now()))
        self.assertTrue(await self.db.paid_channel(-100123))
        await self.db.execute('DROP TABLE paid_order_channels')
        await self.db.init()
        self.assertTrue(await self.db.paid_channel(-100123))
        await self.db.execute("UPDATE orders SET status='expired' WHERE id='order'")
        self.assertFalse(await self.db.paid_channel(-100123))
        await self.db.execute("UPDATE orders SET status='paid',channels='[-100456]' WHERE id='order'")
        self.assertFalse(await self.db.paid_channel(-100123))
        self.assertTrue(await self.db.paid_channel(-100456))
        await self.db.execute("DELETE FROM orders WHERE id='order'")
        self.assertFalse(await self.db.paid_channel(-100456))
