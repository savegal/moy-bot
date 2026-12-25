"""Regression tests for access delivery, channel binding, and join-request approval audit fixes."""
from __future__ import annotations

from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import ApproveChatJoinRequest

from aurora_bot.access import AccessManager
from aurora_bot.db import Database, in_seconds, now
from aurora_bot.handlers_admin import extend
from aurora_bot.service import Shop, ShopError, channel_link_conflicts, ensure_non_partner_channels


class AccessBindingAuditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.db = Database(f'{self.tmp.name}/test.sqlite3')
        await self.db.init()
        self.shop = Shop(self.db)
        self.access = AccessManager(self.db, self.shop)
        await self.db.register(101, 'alice', 'Alice', via_start=True)
        await self.db.register(99, 'admin', 'Admin', via_start=True)
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111', duration_days=7 WHERE id=1")

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def _buy(self, charge_id: str, *, tariff_id: int = 1, user_id: int = 101) -> dict:
        order = await self.shop.create_order(user_id, tariff_id, 'stars')
        await self.shop.settle_stars(order['id'], user_id, order['amount_stars'], charge_id)
        return await self.shop.order(order['id'])

    async def test_replace_tariff_delivery_skips_refund_pending_and_records_verified_rights(self):
        normal_paid = await self._buy('chg-normal')
        await self.db.register(202, 'bob', 'Bob', via_start=True)
        refund_paid = await self._buy('chg-refund', user_id=202)
        await self.db.execute(
            'UPDATE orders SET refund_requested_at=? WHERE id=?',
            (now(), refund_paid['id']),
        )
        tariff = await self.shop.get_tariff(1)
        active, opened = await self.shop.replace_tariff_delivery(
            tariff, -100222, shared_url='https://t.me/+NewVerified',
            actor=99, channel_title='Новый канал', verified_rights=True,
        )
        self.assertEqual((active, opened), (1, 0))

        normal_purchase = await self.db.read('SELECT id FROM purchases WHERE order_id=?', (normal_paid['id'],))
        refund_purchase = await self.db.read('SELECT id FROM purchases WHERE order_id=?', (refund_paid['id'],))
        self.assertEqual((await self.shop.purchase_grants(normal_purchase['id']))[0]['chat_id'], -100222)
        self.assertEqual((await self.shop.purchase_grants(refund_purchase['id']))[0]['chat_id'], -100111)

        wc = await self.db.read('SELECT title, is_admin, can_invite, rights_at FROM welcome_channels WHERE chat_id=-100222')
        self.assertEqual((wc['title'], wc['is_admin'], wc['can_invite']), ('Новый канал', 1, 1))
        self.assertGreater(wc['rights_at'], 0)

    async def test_partner_channel_cannot_be_bound_and_corrected_link_conflicts_detected(self):
        await self.db.register(500, 'partner', 'Partner', via_start=True)
        await self.db.execute(
            "INSERT INTO partners(user_id,project_name,contact,share_pct,status,created_at) VALUES(500,'P','@p',50,'active',?)",
            (now(),),
        )
        await self.db.execute(
            "INSERT INTO welcome_channels(chat_id,title,is_admin,can_invite,enabled,owner_type,partner_id) VALUES(-100777,'Partner',1,1,1,'partner',500)"
        )
        tariff = await self.shop.get_tariff(1)
        with self.assertRaises(ShopError):
            await self.shop.replace_tariff_delivery(tariff, -100777, shared_url='https://t.me/+Prt', actor=99)
        with self.assertRaises(ShopError):
            await self.db.atomic(lambda con: ensure_non_partner_channels(con, [-100777]))

        order = await self._buy('chg-corr')
        purchase = await self.db.read('SELECT id FROM purchases WHERE order_id=?', (order['id'],))
        grant = (await self.shop.purchase_grants(purchase['id']))[0]
        await self.db.execute(
            "INSERT INTO corrected_access_links(grant_id,url) VALUES(?, 'https://t.me/+Corrected1')",
            (grant['id'],),
        )
        self.assertTrue(await self.db.atomic(
            lambda con: channel_link_conflicts(con, -100999, 'https://t.me/+Corrected1')
        ))
        self.assertFalse(await self.db.atomic(
            lambda con: channel_link_conflicts(con, -100111, 'https://t.me/+Corrected1')
        ))

    async def test_extend_does_not_reopen_retired_channel_grant(self):
        order = await self._buy('chg-old')
        purchase = await self.db.read('SELECT id FROM purchases WHERE order_id=?', (order['id'],))
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE id=?', (in_seconds(-3600), purchase['id']))
        await self.db.execute("UPDATE grants SET state='expired' WHERE purchase_id=?", (purchase['id'],))
        await self.db.execute("UPDATE orders SET notice_sent=1 WHERE id=?", (order['id'],))
        await self.db.execute(
            "INSERT INTO tariff_channel_links(tariff_id,chat_id,retired_at) VALUES(1,-100111,?)",
            (now(),),
        )
        msg = SimpleNamespace(
            text='7',
            from_user=SimpleNamespace(id=99),
            answer=AsyncMock(),
        )
        state = SimpleNamespace(get_data=AsyncMock(return_value={'pid': purchase['id']}), clear=AsyncMock())
        await extend(msg, state, self.db, self.access)

        grant = await self.db.read('SELECT state FROM grants WHERE purchase_id=?', (purchase['id'],))
        refreshed_order = await self.shop.order(order['id'])
        self.assertEqual(grant['state'], 'expired')
        self.assertEqual(refreshed_order['notice_sent'], 1)
        self.assertIn('уже заменён', msg.answer.await_args.args[0])

    async def test_join_request_prefers_permanent_grant_and_handles_already_participant(self):
        await self.db.execute("UPDATE tariffs SET channel_ids='-100333', duration_days=0 WHERE id=2")
        await self.db.execute("UPDATE tariffs SET channel_ids='-100333', duration_days=7 WHERE id=3")
        perm_order = await self._buy('chg-perm', tariff_id=2)
        trial_order = await self._buy('chg-trial', tariff_id=3)
        perm_pid = (await self.db.read('SELECT id FROM purchases WHERE order_id=?', (perm_order['id'],)))['id']
        trial_pid = (await self.db.read('SELECT id FROM purchases WHERE order_id=?', (trial_order['id'],)))['id']

        req = SimpleNamespace(
            chat=SimpleNamespace(id=-100333),
            from_user=SimpleNamespace(id=101),
            approve=AsyncMock(),
            decline=AsyncMock(),
        )
        with patch('aurora_bot.access.resolve_join_request', new_callable=AsyncMock) as resolve:
            self.assertEqual(await self.access.on_join_request(req), 'approved')
            resolve.assert_awaited_once_with(req, 'approve')
        perm_grant = await self.db.read('SELECT state FROM grants WHERE purchase_id=?', (perm_pid,))
        trial_grant = await self.db.read('SELECT state FROM grants WHERE purchase_id=?', (trial_pid,))
        self.assertEqual(perm_grant['state'], 'joined')
        self.assertEqual(trial_grant['state'], 'need_link')

        already = TelegramBadRequest(
            method=ApproveChatJoinRequest(chat_id=-100333, user_id=101),
            message='Bad Request: USER_ALREADY_PARTICIPANT',
        )
        with patch('aurora_bot.access.resolve_join_request', side_effect=already):
            self.assertEqual(await self.access.on_join_request(req), 'approved')
