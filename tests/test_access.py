from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace as NS
import tempfile
import unittest
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import RefundStarPayment

from aurora_bot.access import AccessManager
from aurora_bot.alerts import dispatch_abandoned_cart_reminders, dispatch_whale_alerts
from aurora_bot.config import Config
from aurora_bot.db import Database, in_seconds, now
from aurora_bot.service import Shop, channels_of
from aurora_bot.workers import maintain_access


class FakeBot:
    def __init__(self):
        self.created=[]
        self.revoke=[]
        self.messages=[]
        self.banned=[]
        self.unbanned=[]
        self.member_status = 'member'
        self.fail_invites=False

    async def create_chat_invite_link(self, *, chat_id, name, expire_date, creates_join_request):
        if self.fail_invites:
            raise RuntimeError('not admin')
        self.created.append((chat_id,name,expire_date,creates_join_request))
        return NS(invite_link=f'https://t.me/+test-{chat_id}-{len(self.created)}')

    async def send_message(self,uid,text,**kwargs):
        self.messages.append((uid,text))

    async def revoke_chat_invite_link(self,chat_id,url):
        self.revoke.append((chat_id,url))

    async def get_chat_member(self, chat_id, uid):
        return NS(status=self.member_status)

    async def ban_chat_member(self,chat_id,uid, *, until_date):
        self.banned.append((chat_id,uid))

    async def unban_chat_member(self,chat_id,uid,only_if_banned):
        self.unbanned.append((chat_id,uid))


class FakeRequest:
    def __init__(self, uid, chat, link):
        self.from_user=NS(id=uid)
        self.chat=NS(id=chat)
        self.invite_link=NS(invite_link=link)
        self.approved=self.declined=False
    async def approve(self): self.approved=True
    async def decline(self): self.declined=True


class AccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.db=Database(str(Path(self.temp.name)/'db.sqlite3'))
        await self.db.init()
        await self.db.register(101,'user','Test')
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111',duration_days=1 WHERE id=1")
        self.shop=Shop(self.db)
        self.bot=FakeBot()
        self.access=AccessManager(self.db,self.shop)

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def paid(self):
        order=await self.shop.create_order(101,1,'stars')
        await self.shop.settle(order['id'],'stars',charge_id=order['id'])
        return order

    async def test_provision_and_secure_join(self):
        order=await self.paid()
        await self.access.provision(self.bot)
        self.assertEqual(len(self.bot.created),1)
        self.assertTrue(self.bot.created[0][3])
        self.assertEqual(len(self.bot.messages),1)
        await self.access.provision(self.bot)
        self.assertEqual(len(self.bot.messages),1)
        purchase=(await self.shop.purchases(101))[0]
        grant=(await self.shop.purchase_grants(purchase['id']))[0]
        wrong=FakeRequest(202,grant['chat_id'],grant['invite_url'])
        self.assertEqual(await self.access.on_join_request(wrong),'denied')
        self.assertTrue(wrong.declined)
        correct=FakeRequest(101,grant['chat_id'],grant['invite_url'])
        self.assertEqual(await self.access.on_join_request(correct),'approved')
        self.assertTrue(correct.approved)
        joined=(await self.shop.purchase_grants(purchase['id']))[0]
        self.assertEqual(joined['state'],'joined')

    async def configure_bundle(self):
        channels = [-100111, -100222, -100333, -100444, -100555]
        for tariff_id, channel_id in enumerate(channels, 1):
            await self.db.execute('UPDATE tariffs SET channel_ids=? WHERE id=?', (str(channel_id), tariff_id))
        return channels[-1:] + channels[:-1]

    async def test_bundle_payment_approves_requests_to_all_included_channels(self):
        channels = await self.configure_bundle()
        await self.db.init()
        order = await self.shop.create_order(101, 5, 'stars')
        self.assertEqual(json.loads(order['channels']), channels)
        request = FakeRequest(101, channels[1], 'https://t.me/+bundle-post-link')
        self.assertEqual(await self.access.on_join_request(request), 'denied')

        await self.shop.settle(order['id'], 'stars', charge_id=order['id'])
        for chat_id in channels:
            request = FakeRequest(101, chat_id, 'https://t.me/+bundle-post-link')
            self.assertEqual(await self.access.on_join_request(request), 'approved')
            self.assertTrue(request.approved)
        unrelated = await self.shop.create_order(101, 1, 'stars')
        self.assertEqual(json.loads(unrelated['channels']), channels[1:2])

        await self.shop.refund_stars(order['id'], order['amount_stars'])
        request = FakeRequest(101, channels[1], 'https://t.me/+bundle-post-link')
        self.assertEqual(await self.access.on_join_request(request), 'denied')
        self.assertTrue(request.declined)

    async def test_bundle_migration_updates_active_purchases_and_issued_orders_once(self):
        channels = await self.configure_bundle()
        await self.db.register(202)
        await self.db.register(303)
        paid = await self.shop.create_order(101, 5, 'stars')
        pending = await self.shop.create_order(202, 5, 'stars')
        refunded = await self.shop.create_order(303, 5, 'stars')
        for order in (paid, refunded):
            await self.shop.settle(order['id'], 'stars', charge_id=order['id'])
        await self.shop.refund_stars(refunded['id'], refunded['amount_stars'])
        self.assertEqual(json.loads(paid['channels']), channels[:1])
        self.assertEqual(await self.access.on_join_request(FakeRequest(101, channels[1], '')), 'denied')

        await self.db.init()
        await self.db.init()
        self.assertEqual(channels_of((await self.shop.get_tariff(5))['channel_ids']), channels)
        self.assertEqual(json.loads((await self.shop.order(pending['id']))['channels']), channels)
        for user_id, expected_channels in ((101, channels), (303, channels[:1])):
            grants = await self.db.read('SELECT chat_id FROM grants WHERE user_id=? ORDER BY id', (user_id,), many=True)
            self.assertEqual([grant['chat_id'] for grant in grants], expected_channels)
        self.assertEqual(await self.access.on_join_request(FakeRequest(101, channels[1], '')), 'approved')
        self.assertEqual(await self.access.on_join_request(FakeRequest(303, channels[1], '')), 'denied')
        await self.shop.settle(pending['id'], 'stars', charge_id=pending['id'])
        self.assertEqual(await self.access.on_join_request(FakeRequest(202, channels[1], '')), 'approved')

    async def test_failed_invite_retry(self):
        await self.paid()
        self.bot.fail_invites=True
        await self.access.provision(self.bot)
        self.assertEqual(len(self.bot.messages),0)
        state=(await self.db.read('SELECT state FROM grants'))['state']
        self.assertEqual(state,'error')
        # Simulate the two-minute cooldown having passed.
        await self.db.execute('UPDATE grants SET processing_at=?',((datetime.now(timezone.utc)-timedelta(minutes=5)).isoformat(),))
        self.bot.fail_invites=False
        await self.access.provision(self.bot)
        self.assertEqual(len(self.bot.messages),1)

    async def test_expiry_removes_membership(self):
        await self.paid()
        await self.access.provision(self.bot)
        purchase=(await self.shop.purchases(101))[0]
        grant=(await self.shop.purchase_grants(purchase['id']))[0]
        await self.access.on_join_request(FakeRequest(101,grant['chat_id'],grant['invite_url']))
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE id=?',
           ((datetime.now(timezone.utc)-timedelta(days=1)).isoformat(),purchase['id']))
        await self.access.revoke_expired(self.bot)
        self.assertEqual(self.bot.banned,[(-100111,101)])
        self.assertEqual(self.bot.unbanned,[])
        self.assertEqual((await self.shop.purchase_grants(purchase['id']))[0]['state'],'expired')

    async def test_overlapping_active_grants_prevent_kick(self):
        first = await self.paid()
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE order_id=?', (in_seconds(1800), first['id']))
        await self.paid()
        await self.access.provision(self.bot)
        purchases=await self.shop.purchases(101)
        earlier=purchases[-1]
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE id=?',
           ((datetime.now(timezone.utc)-timedelta(days=1)).isoformat(),earlier['id']))
        await self.access.revoke_expired(self.bot)
        self.assertEqual(self.bot.banned,[])
        self.assertEqual((await self.shop.purchase_grants(earlier['id']))[0]['state'],'expired')

    async def test_refresh_joined_access(self):
        await self.paid()
        await self.access.provision(self.bot)
        purchase=(await self.shop.purchases(101))[0]
        grant=(await self.shop.purchase_grants(purchase['id']))[0]
        await self.access.on_join_request(FakeRequest(101,grant['chat_id'],grant['invite_url']))
        self.assertTrue(await self.access.refresh_user(self.bot,101,grant['id']))
        self.assertEqual(len(self.bot.created),2)
        new=(await self.shop.purchase_grants(purchase['id']))[0]
        self.assertNotEqual(new['invite_url'],grant['invite_url'])

    async def test_refresh_near_expiry_preserves_removal_job(self):
        await self.paid()
        await self.access.provision(self.bot)
        grant = await self.db.read('SELECT * FROM grants')
        await self.access.on_join_request(FakeRequest(101, grant['chat_id'], grant['invite_url']))
        await self.db.execute('UPDATE purchases SET expires_at=?', (in_seconds(10),))
        self.assertFalse(await self.access.refresh_user(self.bot, 101, grant['id']))
        await self.db.execute('UPDATE purchases SET expires_at=?', (in_seconds(-10),))
        await self.access.revoke_expired(self.bot)
        self.assertEqual(self.bot.banned, [(-100111, 101)])

    async def test_failed_notification_does_not_block_next_order(self):
        first = await self.paid()
        await self.db.register(202)
        second = await self.shop.create_order(202, 1, 'stars')
        await self.shop.settle(second['id'], 'stars', charge_id=second['id'])
        await self.db.execute('UPDATE orders SET paid_at=? WHERE id=?', (in_seconds(-60), first['id']))
        send = self.bot.send_message

        async def fail_first(uid, text):
            if uid == 101:
                raise RuntimeError('buyer blocked bot')
            await send(uid, text)

        self.bot.send_message = fail_first
        await self.access.provision(self.bot, limit=1)
        await self.access.provision(self.bot, limit=1)
        self.assertEqual([uid for uid, _ in self.bot.messages], [202])

    async def test_expiry_does_not_lift_a_moderator_ban(self):
        await self.paid()
        self.bot.member_status = 'kicked'
        await self.db.execute('UPDATE purchases SET expires_at=?', (in_seconds(-1),))
        await self.access.revoke_expired(self.bot)
        self.assertEqual(self.bot.banned, [])
        self.assertEqual(self.bot.unbanned, [])
        self.assertEqual((await self.db.read('SELECT state FROM grants'))['state'], 'expired')

    async def test_delivery_rechecks_refund_after_batch_selection(self):
        await self.db.execute("""UPDATE tariffs SET channel_ids='',duration_days=0,
            delivery_urls='["https://t.me/+TestInvite"]' WHERE id=1""")
        first = await self.paid()
        await self.db.register(202)
        second = await self.shop.create_order(202, 1, 'stars')
        await self.shop.settle(second['id'], 'stars', charge_id=second['id'])
        await self.db.execute('UPDATE orders SET paid_at=? WHERE id=?', (in_seconds(-60), first['id']))
        entered, release = asyncio.Event(), asyncio.Event()
        sent = []

        async def send(uid, text, **kwargs):
            sent.append(uid)
            if uid == 101:
                entered.set()
                await release.wait()

        delivery = asyncio.create_task(self.access.provision(NS(send_message=send)))
        await asyncio.wait_for(entered.wait(), timeout=2)
        refund = asyncio.create_task(self.shop.refund_stars(second['id'], second['amount_stars'], order_id=second['id']))
        await asyncio.sleep(0)
        release.set()
        _, changed = await asyncio.gather(delivery, refund)
        self.assertTrue(changed)
        self.assertEqual(sent, [101])
        self.assertEqual((await self.shop.order(second['id']))['notice_sent'], 0)

    async def test_ambiguous_refund_pauses_delivery_until_reconciled(self):
        await self.db.execute("""UPDATE tariffs SET channel_ids='',duration_days=0,
            delivery_urls='["https://t.me/+TestInvite"]' WHERE id=1""")
        order = await self.paid()
        with self.assertRaises(TimeoutError):
            await self.shop.refund_stars(order['id'], order['amount_stars'], user_id=101, order_id=order['id'],
                                         request_refund=AsyncMock(side_effect=TimeoutError))
        sender = NS(send_message=AsyncMock())
        await self.access.provision(sender)
        sender.send_message.assert_not_awaited()
        self.assertTrue((await self.shop.order(order['id']))['refund_requested_at'])
        self.assertTrue(await self.shop.refund_stars(order['id'], order['amount_stars'], order_id=order['id']))
        self.assertIsNone((await self.shop.order(order['id']))['refund_requested_at'])

    async def test_rejected_refund_preserves_delivery(self):
        order = await self.paid()
        method = RefundStarPayment(user_id=101, telegram_payment_charge_id=order['id'])
        for error in (TelegramBadRequest(method=method, message='BALANCE_TOO_LOW'),
                      TelegramForbiddenError(method=method, message='Forbidden'),
                      TelegramRetryAfter(method=method, message='Retry later', retry_after=10)):
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(type(error)):
                    await self.shop.refund_stars(order['id'], order['amount_stars'], user_id=101,
                        order_id=order['id'], request_refund=AsyncMock(side_effect=error))
                self.assertIsNone((await self.shop.order(order['id']))['refund_requested_at'])
        self.assertFalse(await self.shop.refund_stars(order['id'], order['amount_stars'], user_id=101,
            order_id=order['id'], request_refund=AsyncMock(return_value=False)))
        await self.access.provision(self.bot)
        self.assertEqual(len(self.bot.messages), 1)

    async def test_rejected_retry_does_not_clear_ambiguous_refund(self):
        order = await self.paid()
        with self.assertRaises(TimeoutError):
            await self.shop.refund_stars(order['id'], order['amount_stars'], user_id=101,
                order_id=order['id'], request_refund=AsyncMock(side_effect=TimeoutError))
        previous = (await self.shop.order(order['id']))['refund_requested_at']
        self.assertFalse(await self.shop.refund_stars(order['id'], order['amount_stars'], user_id=101,
            order_id=order['id'], request_refund=AsyncMock(return_value=False)))
        self.assertEqual((await self.shop.order(order['id']))['refund_requested_at'], previous)
        await self.access.provision(self.bot)
        self.assertEqual(self.bot.messages, [])

    async def test_already_refunded_response_closes_access(self):
        order = await self.paid()
        method = RefundStarPayment(user_id=101, telegram_payment_charge_id=order['id'])
        self.assertTrue(await self.shop.refund_stars(order['id'], order['amount_stars'], user_id=101,
            order_id=order['id'], request_refund=AsyncMock(side_effect=TelegramBadRequest(
                method=method, message='Bad Request: CHARGE_ALREADY_REFUNDED'))))
        self.assertEqual((await self.shop.order(order['id']))['status'], 'refunded')
        await self.access.provision(self.bot)
        self.assertEqual(self.bot.messages, [])

    async def test_whale_radar_alerts_vip_high_ticket_custom_and_ltv_once(self):
        cfg = Config('123:mock', frozenset({901, 902}))
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111' WHERE id=2")
        await self.db.set_setting('purchase_alerts_enabled', '0')

        # Low-ticket 190 RUB order: no alert when only Whale Radar is enabled
        small = await self.paid()
        await maintain_access(self.bot, self.db, self.access, cfg)
        self.assertEqual([uid for uid, _ in self.bot.messages if uid in cfg.admin_ids], [])
        self.assertEqual((await self.db.read('SELECT whale_alert_sent FROM orders WHERE id=?', (small['id'],)))['whale_alert_sent'], 1)

        # Cumulative LTV crosses 1500 RUB (190 + 590 + 590 + 590 = 1960) -> alerts both admins once
        o2 = await self.shop.create_order(101, 2, 'stars')
        await self.shop.settle(o2['id'], 'stars', charge_id='w-ltv-2')
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE order_id=?', (in_seconds(-1), o2['id']))
        o3 = await self.shop.create_order(101, 2, 'stars')
        await self.shop.settle(o3['id'], 'stars', charge_id='w-ltv-3')
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE order_id=?', (in_seconds(-1), o3['id']))
        o4 = await self.shop.create_order(101, 2, 'stars')
        await self.shop.settle(o4['id'], 'stars', charge_id='w-ltv-4')
        self.bot.messages.clear()
        sent = await dispatch_whale_alerts(self.bot, self.db, cfg)
        self.assertEqual(sent, 1)
        admin_recipients = sorted(uid for uid, _ in self.bot.messages if uid in cfg.admin_ids)
        self.assertEqual(admin_recipients, [901, 902])
        self.assertIn('РАДАР КИТОВ', self.bot.messages[0][1])
        self.assertEqual(await dispatch_whale_alerts(self.bot, self.db, cfg), 0)

        # High-ticket Diamond tariff purchase triggers admin whale alert too
        await self.db.register(303, 'rich', 'Rich')
        await self.db.execute("UPDATE tariffs SET channel_ids='-1003', active=1 WHERE id=7")
        hi_ord = await self.shop.create_order(303, 7, 'cryptopay')
        await self.shop.set_external(hi_ord['id'], 'cryptopay', 'cp-rich', 'https://t.me/CryptoBot?start=Rich')
        await self.shop.settle(hi_ord['id'], 'cryptopay', external_id='cp-rich')
        self.bot.messages.clear()
        sent2 = await dispatch_whale_alerts(self.bot, self.db, cfg)
        self.assertEqual(sent2, 1)
        self.assertEqual(sorted(uid for uid, _ in self.bot.messages), [901, 902])
        self.assertEqual(await dispatch_whale_alerts(self.bot, self.db, cfg), 0)

    async def test_purchase_alerts_notify_admins_on_every_paid_order_once(self):
        cfg = Config('123:mock', frozenset({901, 902}))
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111' WHERE id IN (1, 2, 7)")

        # Enabled by default: low-ticket order notifies all admins once.
        small = await self.paid()
        await maintain_access(self.bot, self.db, self.access, cfg)
        admin_msgs = [(uid, msg) for uid, msg in self.bot.messages if uid in cfg.admin_ids]
        self.assertEqual(sorted(uid for uid, _ in admin_msgs), [901, 902])
        self.assertIn('НОВАЯ ПОКУПКА', admin_msgs[0][1])
        self.assertIn('@user', admin_msgs[0][1])
        self.assertIn('Telegram Stars', admin_msgs[0][1])
        self.assertIn('Покупок: <b>1</b>', admin_msgs[0][1])
        self.assertEqual(
            (await self.db.read('SELECT whale_alert_sent FROM orders WHERE id=?', (small['id'],)))['whale_alert_sent'],
            1,
        )
        self.bot.messages.clear()
        self.assertEqual(await dispatch_whale_alerts(self.bot, self.db, cfg), 0)
        self.assertEqual(self.bot.messages, [])

        # Failed Telegram delivery keeps whale_alert_sent=0 and retries cleanly.
        await self.db.register(303, 'bob', 'Bob')
        await self.db.register(500, 'partner500', 'Partner500')
        await self.db.execute(
            "INSERT INTO partners(user_id,project_name,contact,share_pct,status,created_at) VALUES(500,'PartnerNet','@p',60,'active',?)",
            (now(),),
        )
        await self.db.execute(
            "UPDATE users SET source_kind='partner', source_partner_id=500, source_locked_until=? WHERE user_id=303",
            (in_seconds(30 * 86400),),
        )
        await self.db.execute("INSERT INTO promos(code,discount,max_uses,enabled) VALUES('ALL10',50,10,1)")
        await self.shop.activate_promo(303, 'ALL10')
        p_ord = await self.shop.create_order(303, 2, 'cryptopay')
        await self.shop.set_external(p_ord['id'], 'cryptopay', 'cp-bob-2', 'https://t.me/CryptoBot?start=cpb2')
        await self.shop.settle(p_ord['id'], 'cryptopay', external_id='cp-bob-2')

        failing_bot = AsyncMock()
        failing_bot.send_message = AsyncMock(side_effect=RuntimeError('tg down'))
        self.assertEqual(await dispatch_whale_alerts(failing_bot, self.db, cfg), 0)
        self.assertEqual(
            (await self.db.read('SELECT whale_alert_sent FROM orders WHERE id=?', (p_ord['id'],)))['whale_alert_sent'],
            0,
        )

        self.assertEqual(await dispatch_whale_alerts(self.bot, self.db, cfg), 1)
        retry_msgs = [msg for uid, msg in self.bot.messages if uid in cfg.admin_ids]
        self.assertEqual(len(retry_msgs), 2)
        self.assertIn('НОВАЯ ПОКУПКА', retry_msgs[0])
        self.assertIn('Crypto Pay', retry_msgs[0])
        self.assertIn('ALL10', retry_msgs[0])
        self.assertIn('PartnerNet', retry_msgs[0])

        # VIP/Diamond purchase produces only ONE alert (Whale Radar), never two.
        self.bot.messages.clear()
        await self.db.execute('UPDATE tariffs SET active=1 WHERE id=7')
        vip = await self.shop.create_order(303, 7, 'stars')
        await self.shop.settle(vip['id'], 'stars', charge_id='chg-vip-single')
        self.assertEqual(await dispatch_whale_alerts(self.bot, self.db, cfg), 1)
        vip_msgs = [msg for uid, msg in self.bot.messages if uid in cfg.admin_ids]
        self.assertEqual(len(vip_msgs), 2)  # 1 alert per admin (2 admins)
        self.assertIn('РАДАР КИТОВ', vip_msgs[0])

        # Manual admin free grant never triggers purchase alerts.
        self.bot.messages.clear()
        free_ord = await self.shop.create_order(101, 1, 'admin')
        await self.shop.settle(free_ord['id'], 'admin')
        self.assertEqual(await dispatch_whale_alerts(self.bot, self.db, cfg), 0)
        self.assertEqual(self.bot.messages, [])

    async def test_send_notice_includes_channel_invite_buttons_for_channel_ids_tariff(self):
        await self.db.execute("UPDATE tariffs SET channel_ids='-1001,-1002' WHERE id=1")
        await self.paid()
        sent_calls = []

        class MarkupBot(FakeBot):
            async def send_message(self, uid, text, reply_markup=None):
                sent_calls.append((uid, text, reply_markup))

        markup_bot = MarkupBot()
        await self.access.provision(markup_bot)
        self.assertEqual(len(sent_calls), 1)
        uid, text, markup = sent_calls[0]
        self.assertEqual(uid, 101)
        urls = [b.url for row in markup.inline_keyboard for b in row if getattr(b, 'url', None)]
        self.assertEqual(len(urls), 2)
        self.assertTrue(all(u.startswith('https://t.me/+test-') for u in urls))

    async def test_abandoned_cart_reminder_checks_the_latest_invoice_and_sends_once(self):
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111' WHERE id IN (1, 2, 3)")
        await self.db.execute('UPDATE tariffs SET rub=600, stars=300, duration_days=3 WHERE id=1')
        await self.db.execute('UPDATE tariffs SET rub=400, stars=200, duration_days=30 WHERE id=3')
        await self.db.register(202, 'abandoned', 'Abandoned')
        await self.db.register(303, 'fresh', 'Fresh')
        await self.db.register(404, 'ancient', 'Ancient')

        # Two external invoices and a later Stars preview. Only the latest real attempt matters.
        o_old = await self.shop.create_order(202, 2, '2328')
        o_recent = await self.shop.create_order(202, 2, 'cryptopay')
        await self.db.execute(
            'UPDATE orders SET created_at=?, expires_at=? WHERE id IN (?, ?)',
            (in_seconds(-35 * 60), in_seconds(-5 * 60), o_old['id'], o_recent['id']),
        )
        await self.db.execute("UPDATE orders SET external_id='old',payment_url='https://t.me/old_invoice' WHERE id=?",
                              (o_old['id'],))
        await self.db.execute(
            'UPDATE orders SET created_at=?, expires_at=? WHERE id=?',
            (in_seconds(-2 * 60), in_seconds(60), o_recent['id']),
        )
        # User 101: has an aged unpaid cart, BUT already has a paid order -> skipped
        await self.paid()
        o_buyer = await self.shop.create_order(101, 2, 'stars')
        await self.db.execute('UPDATE orders SET created_at=? WHERE id=?', (in_seconds(-30 * 60), o_buyer['id']))
        # User 303: an external invoice without a payment link is incomplete.
        o_fresh = await self.shop.create_order(303, 2, 'stars')
        await self.db.execute("UPDATE orders SET provider='sbp', external_id='incomplete', created_at=? WHERE id=?",
                              (in_seconds(-25 * 60), o_fresh['id']))
        # User 404: pending 6 hours ago -> stale, outside 4h window
        o_ancient = await self.shop.create_order(404, 2, 'stars')
        await self.db.execute('UPDATE orders SET created_at=? WHERE id=?', (in_seconds(-6 * 3600), o_ancient['id']))

        sent_calls = []

        class MarkupBot(FakeBot):
            async def send_message(self, uid, text, reply_markup=None):
                sent_calls.append((uid, text, reply_markup))

        markup_bot = MarkupBot()
        await self.db.execute("UPDATE orders SET provider='sbp', external_id='recent' WHERE id=?", (o_recent['id'],))
        await self.shop.mark_invoice_sent(o_recent['id'], 'https://t.me/current_invoice')
        preview = await self.shop.create_order(202, 2, 'stars')
        await self.shop.mark_invoice_sent(preview['id'], 'https://t.me/newest_preview')
        self.assertEqual(await dispatch_abandoned_cart_reminders(markup_bot, self.db, self.shop), 0)
        await self.db.execute('UPDATE orders SET invoice_sent_at=? WHERE id=?',
                              (in_seconds(-16 * 60), o_recent['id']))
        count = await dispatch_abandoned_cart_reminders(markup_bot, self.db, self.shop)
        self.assertEqual(count, 1)
        self.assertEqual([uid for uid, _, _ in sent_calls], [202])
        cbs = [b.callback_data.split(':', 2)[2] for row in sent_calls[0][2].inline_keyboard for b in row]
        self.assertIn('pay_options:2', cbs)
        self.assertIn('pay_options:3', cbs)
        self.assertNotIn('pay_options:1', cbs)
        self.assertIn('catalog', cbs)
        self.assertEqual((await self.shop.order(preview['id']))['cart_reminder_sent'], 0)
        self.assertEqual((await self.shop.order(o_old['id']))['cart_reminder_sent'], 0)
        self.assertEqual((await self.shop.order(o_recent['id']))['cart_reminder_sent'], 1)
        self.assertIn('пока не подтверждена', sent_calls[0][1])
        self.assertEqual(await dispatch_abandoned_cart_reminders(markup_bot, self.db, self.shop), 0)

    async def test_send_notice_and_access_card_show_channel_titles_from_welcome_channels(self):
        from aurora_bot.handlers_user import access_card

        await self.db.execute("UPDATE tariffs SET channel_ids='-1001,-1002' WHERE id=1")
        await self.db.execute(
            "INSERT INTO welcome_channels(chat_id,title,is_admin,can_invite,enabled,auto_approve) VALUES(-1001,'Архив ТикТок',1,1,0,0)"
        )
        await self.db.execute(
            "INSERT INTO welcome_channels(chat_id,title,is_admin,can_invite,enabled,auto_approve) VALUES(-1002,'Скрытый архив',1,1,0,0)"
        )
        order = await self.paid()
        sent_calls = []

        class MarkupBot(FakeBot):
            async def send_message(self, uid, text, reply_markup=None):
                sent_calls.append((uid, text, reply_markup))

        await self.access.provision(MarkupBot())
        notice_btns = [b.text for row in sent_calls[0][2].inline_keyboard for b in row]
        self.assertIn('🔗 Войти · Архив ТикТок', notice_btns)
        self.assertIn('🔗 Войти · Скрытый архив', notice_btns)

        await self.db.execute("INSERT INTO product_channel_links(chat_id,url) VALUES(-1001,'https://t.me/+ch1')")
        await self.db.execute("INSERT INTO product_channel_links(chat_id,url) VALUES(-1002,'https://t.me/+ch2')")
        purchase = await self.db.read('SELECT id FROM purchases WHERE order_id=?', (order['id'],))
        call = NS(
            data=f"access_card:{purchase['id']}",
            from_user=NS(id=101, username='user', full_name='Test'),
            answer=AsyncMock(),
            message=NS(answer=AsyncMock(), rich_message=None, bot=None),
        )
        await access_card(call, self.shop)
        card_btns = [b.text for row in call.message.answer.await_args.kwargs['reply_markup'].inline_keyboard for b in row]
        self.assertIn('🔗 Войти · Архив ТикТок', card_btns)
        self.assertIn('🔗 Войти · Скрытый архив', card_btns)


if __name__ == '__main__': unittest.main()
