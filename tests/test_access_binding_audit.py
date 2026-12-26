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
from aurora_bot.handlers_admin import extend, save_product_channel_links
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
        # The historical grant is retained, but no longer usable for admission.
        paused = await self.db.read('SELECT chat_id FROM grants WHERE purchase_id=?', (refund_purchase['id'],), many=True)
        self.assertEqual(paused, [{'chat_id': -100111}])
        self.assertEqual(await self.shop.purchase_grants(refund_purchase['id']), [])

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
        # Superseded/expired corrected links must not permanently poison binding the URL to its real channel.
        await self.db.execute("UPDATE grants SET superseded_at=? WHERE id=?", (now(), grant['id']))
        self.assertFalse(await self.db.atomic(
            lambda con: channel_link_conflicts(con, -100999, 'https://t.me/+Corrected1')
        ))

    async def test_extend_does_not_reopen_retired_channel_grant(self):
        order = await self._buy('chg-old')
        purchase = await self.db.read('SELECT id, expires_at FROM purchases WHERE order_id=?', (order['id'],))
        expired_at = in_seconds(-3600)
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE id=?', (expired_at, purchase['id']))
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
        refreshed_purchase = await self.db.read('SELECT expires_at FROM purchases WHERE id=?', (purchase['id'],))
        refreshed_order = await self.shop.order(order['id'])
        self.assertEqual(grant['state'], 'expired')
        self.assertEqual(refreshed_purchase['expires_at'], expired_at)
        self.assertEqual(refreshed_order['notice_sent'], 1)
        self.assertIn('уже заменён', msg.answer.await_args.args[0])

    async def test_extend_mixed_retired_and_active_channels_hides_retired_in_notice(self):
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111,-100222', duration_days=7 WHERE id=1")
        order = await self._buy('chg-mixed')
        purchase = await self.db.read('SELECT id FROM purchases WHERE order_id=?', (order['id'],))
        await self.db.execute('UPDATE purchases SET expires_at=?, revoked_by_admin=1 WHERE id=?',
                              (in_seconds(-3600), purchase['id']))
        await self.db.execute("UPDATE grants SET state='joined' WHERE purchase_id=? AND chat_id=-100111",
                              (purchase['id'],))
        await self.db.execute("UPDATE grants SET state='expired' WHERE purchase_id=? AND chat_id=-100222",
                              (purchase['id'],))
        await self.db.execute("UPDATE orders SET notice_sent=1 WHERE id=?", (order['id'],))
        await self.db.execute(
            "INSERT INTO tariff_channel_links(tariff_id,chat_id,retired_at) VALUES(1,-100111,?)",
            (now(),),
        )
        await self.db.execute(
            "INSERT INTO product_channel_links(chat_id,url) VALUES(-100111,'https://t.me/+RetiredShared'),(-100222,'https://t.me/+ActiveShared')"
        )
        msg = SimpleNamespace(text='7', from_user=SimpleNamespace(id=99), answer=AsyncMock())
        state = SimpleNamespace(get_data=AsyncMock(return_value={'pid': purchase['id']}), clear=AsyncMock())
        await extend(msg, state, self.db, self.access)

        old_g = await self.db.read('SELECT id, state FROM grants WHERE purchase_id=? AND chat_id=-100111', (purchase['id'],))
        new_g = await self.db.read('SELECT state FROM grants WHERE purchase_id=? AND chat_id=-100222', (purchase['id'],))
        self.assertEqual(old_g['state'], 'joined')
        self.assertEqual(new_g['state'], 'need_link')
        self.assertIsNone(await self.access.current_shared_invite(101, old_g['id']))
        self.assertIn('уже заменён', msg.answer.await_args.args[0])

        send_bot = SimpleNamespace(send_message=AsyncMock(return_value=True))
        order_row = await self.db.read(
            'SELECT o.*, p.expires_at AS access_expires_at FROM orders o JOIN purchases p ON p.order_id=o.id WHERE o.id=?',
            (order['id'],),
        )
        await self.access.send_notice(send_bot, order_row)
        markup = send_bot.send_message.await_args.kwargs['reply_markup']
        urls = [btn.url for row in markup.inline_keyboard for btn in row if getattr(btn, 'url', None)]
        self.assertEqual(urls, ['https://t.me/+ActiveShared'])

    async def test_save_product_channel_links_skips_revoked_expired_and_refund_pending(self):
        await self.db.execute("UPDATE tariffs SET channel_ids='', delivery_urls='[\"https://t.me/+Legacy\"]', duration_days=0 WHERE id=1")
        active_order = await self._buy('chg-url-ok')
        await self.db.register(202, 'bob', 'Bob', via_start=True)
        revoked_order = await self._buy('chg-url-rev', user_id=202)
        await self.db.register(303, 'carol', 'Carol', via_start=True)
        refund_order = await self._buy('chg-url-ref', user_id=303)
        await self.db.execute(
            'UPDATE purchases SET revoked_by_admin=1, expires_at=? WHERE order_id=?',
            (in_seconds(-60), revoked_order['id']),
        )
        await self.db.execute(
            'UPDATE orders SET refund_requested_at=? WHERE id=?',
            (now(), refund_order['id']),
        )
        await self.db.atomic(lambda con: save_product_channel_links(con, {-100444: 'https://t.me/+Legacy'}))
        grant_rows = await self.db.read('SELECT user_id, chat_id FROM grants ORDER BY user_id', many=True)
        self.assertEqual([(r['user_id'], r['chat_id']) for r in grant_rows], [(101, -100444)])
        self.assertEqual((await self.shop.order(active_order['id']))['delivery_urls'], '[]')
        self.assertNotEqual((await self.shop.order(revoked_order['id']))['delivery_urls'], '[]')
        self.assertNotEqual((await self.shop.order(refund_order['id']))['delivery_urls'], '[]')

    async def test_revoke_grant_ignores_superseded_and_refund_pending_grants(self):
        expiring_order = await self._buy('chg-exp', tariff_id=1)
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111', duration_days=0 WHERE id=2")
        superseded_order = await self._buy('chg-sup', tariff_id=2)
        expiring_pid = (await self.db.read('SELECT id FROM purchases WHERE order_id=?', (expiring_order['id'],)))['id']
        sup_pid = (await self.db.read('SELECT id FROM purchases WHERE order_id=?', (superseded_order['id'],)))['id']
        expiring_grant = (await self.db.read('SELECT id FROM grants WHERE purchase_id=?', (expiring_pid,)))['id']
        await self.db.execute('UPDATE purchases SET expires_at=? WHERE id=?', (in_seconds(-60), expiring_pid))
        await self.db.execute("UPDATE grants SET state='joined', superseded_at=? WHERE purchase_id=?", (now(), sup_pid))

        bot = SimpleNamespace(
            get_chat_member=AsyncMock(return_value=SimpleNamespace(status='member', is_member=True)),
            ban_chat_member=AsyncMock(return_value=True),
            revoke_chat_invite_link=AsyncMock(return_value=True),
        )
        await self.access.revoke_grant(bot, expiring_grant)
        bot.ban_chat_member.assert_awaited_once()
        self.assertEqual((await self.db.read('SELECT state FROM grants WHERE id=?', (expiring_grant,)))['state'], 'expired')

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

    async def test_bundle_v2_migration_and_replace_keep_component_channels(self):
        # Configure tariffs 1..4 as components and #5 as hub-only after a broken replace.
        await self.db.execute("UPDATE tariffs SET channel_ids='-100101', duration_days=0, active=1 WHERE id=1")
        await self.db.execute("UPDATE tariffs SET channel_ids='-100102', duration_days=0, active=1 WHERE id=2")
        await self.db.execute("UPDATE tariffs SET channel_ids='-100103', duration_days=0, active=1 WHERE id=3")
        await self.db.execute("UPDATE tariffs SET channel_ids='-100104', duration_days=0, active=1 WHERE id=4")
        await self.db.execute("UPDATE tariffs SET channel_ids='-100100', duration_days=0, tier='ultra', active=1 WHERE id=5")
        await self.db.execute(
            """INSERT INTO tariff_channel_links(tariff_id,chat_id,url) VALUES
               (1,-100101,'https://t.me/+Comp1'),(2,-100102,'https://t.me/+Comp2'),
               (3,-100103,'https://t.me/+Comp3'),(4,-100104,'https://t.me/+Comp4'),
               (5,-100100,'https://t.me/+Hub0')"""
        )
        # Pretend v1 already ran previously and v2 has not yet run.
        await self.db.set_setting('restore_bundle_channels_v1', '1')
        await self.db.execute("DELETE FROM settings WHERE key='restore_bundle_channels_v2'")

        # Buyer 101 buys #1 then upgrades to #5 (gets only hub -100100 before v2).
        await self._buy('chg-t1-first', tariff_id=1)
        up = await self.shop.create_upgrade_order(101, 5, 'stars')
        await self.shop.settle_stars(up['id'], 101, up['amount_stars'], 'chg-up5')
        await self.db.execute("UPDATE orders SET notice_sent=1 WHERE id=?", (up['id'],))
        # Buyer 202 bought #5 and requested refund -> must NOT get component grants.
        await self.db.register(202, 'bob', 'Bob', via_start=True)
        ref_ord = await self._buy('chg-ref5', tariff_id=5, user_id=202)
        await self.db.execute('UPDATE orders SET refund_requested_at=? WHERE id=?', (now(), ref_ord['id']))

        await self.db.init()
        t5 = await self.shop.get_tariff(5)
        self.assertEqual(t5['channel_ids'], '-100100,-100101,-100102,-100103,-100104')
        up_pid = (await self.db.read('SELECT id FROM purchases WHERE order_id=?', (up['id'],)))['id']
        up_grants = await self.shop.purchase_grants(up_pid)
        self.assertEqual(
            {g['chat_id']: g['shared_url'] for g in up_grants},
            {
                -100100: 'https://t.me/+Hub0',
                -100101: 'https://t.me/+Comp1',
                -100102: 'https://t.me/+Comp2',
                -100103: 'https://t.me/+Comp3',
                -100104: 'https://t.me/+Comp4',
            },
        )
        # No spam DM triggered on existing paid order.
        self.assertEqual((await self.shop.order(up['id']))['notice_sent'], 1)
        # Pending refund order was skipped.
        ref_pid = (await self.db.read('SELECT id FROM purchases WHERE order_id=?', (ref_ord['id'],)))['id']
        self.assertEqual([g['chat_id'] for g in await self.shop.purchase_grants(ref_pid)], [-100100])

        # Replacing bundle hub #5 preserves all 4 component channels and grants.
        await self.shop.replace_tariff_delivery(t5, -100900, shared_url='https://t.me/+HubNew', actor=99)
        t5_after_hub = await self.shop.get_tariff(5)
        self.assertEqual(t5_after_hub['channel_ids'], '-100900,-100101,-100102,-100103,-100104')
        self.assertEqual(
            {g['chat_id'] for g in await self.shop.purchase_grants(up_pid)},
            {-100900, -100101, -100102, -100103, -100104},
        )

        # Replacing component #1 rotates #1 inside bundle #5 as well.
        t1 = await self.shop.get_tariff(1)
        await self.shop.replace_tariff_delivery(t1, -100201, shared_url='https://t.me/+Comp1New', actor=99)
        t5_after_comp = await self.shop.get_tariff(5)
        self.assertEqual(t5_after_comp['channel_ids'], '-100900,-100102,-100103,-100104,-100201')
        comp_grants = {g['chat_id']: g['shared_url'] for g in await self.shop.purchase_grants(up_pid)}
        self.assertEqual(
            comp_grants,
            {
                -100900: 'https://t.me/+HubNew',
                -100102: 'https://t.me/+Comp2',
                -100103: 'https://t.me/+Comp3',
                -100104: 'https://t.me/+Comp4',
                -100201: 'https://t.me/+Comp1New',
            },
        )

    async def test_bundle_repairs_missing_links_on_fresh_and_already_migrated_databases(self):
        for tid in range(1, 6):
            await self.db.execute("UPDATE tariffs SET channel_ids=? WHERE id=?", (str(-100100 - tid), tid))
        await self.db.execute("""INSERT INTO tariff_channel_links(tariff_id,chat_id,url) VALUES
            (1,-100101,'https://t.me/+Comp1'), (2,-100102,'https://t.me/+Comp2'),
            (5,-100102,'https://t.me/+Custom2')""")
        order = await self._buy('bundle-links', tariff_id=5)
        await self.db.init()
        pid = (await self.db.read('SELECT id FROM purchases WHERE order_id=?', (order['id'],)))['id']

        async def check_links():
            grants = await self.shop.purchase_grants(pid)
            self.assertEqual(len(grants), 5)
            links = {g['chat_id']: g['shared_url'] for g in grants}
            self.assertEqual(links[-100101], 'https://t.me/+Comp1')
            self.assertEqual(links[-100102], 'https://t.me/+Custom2')

        await check_links()
        # Simulate a production copy on which v1 and v2 ran in the same startup.
        await self.db.execute('DELETE FROM tariff_channel_links WHERE tariff_id=5 AND chat_id=-100101')
        await self.db.execute("DELETE FROM settings WHERE key='repair_bundle_links_v3'")
        await self.db.init()
        await check_links()

    async def test_existing_bundle_channel_gets_link_even_before_all_components_are_bound(self):
        await self.db.execute("UPDATE tariffs SET channel_ids='-100555,-100111' WHERE id=5")
        await self.db.execute("""INSERT INTO tariff_channel_links(tariff_id,chat_id,url)
            VALUES(1,-100111,'https://t.me/+Comp1')""")
        await self.db.init()
        self.assertEqual((await self.shop.get_tariff(5))['channel_ids'], '-100555,-100111')
        self.assertEqual(await self.db.read("SELECT url FROM tariff_channel_links WHERE tariff_id=5"),
                         {'url': 'https://t.me/+Comp1'})
        self.assertIsNone(await self.db.setting('restore_bundle_channels_v2'))

    async def test_bundle_over_limit_rolls_back_instead_of_losing_components(self):
        ids = ','.join(str(-100100 - n) for n in range(25))
        await self.db.execute('UPDATE tariffs SET channel_ids=? WHERE id=1', (ids,))
        await self.db.execute("UPDATE tariffs SET channel_ids='-100900' WHERE id=5")
        tariff = await self.shop.get_tariff(5)
        with self.assertRaises(ShopError):
            await self.shop.replace_tariff_delivery(tariff, -100901, shared_url='https://t.me/+NewHub', actor=99)
        self.assertEqual((await self.shop.get_tariff(5))['channel_ids'], '-100900')

    async def test_shared_component_replacement_keeps_other_component_in_bundle(self):
        await self.db.execute("UPDATE tariffs SET channel_ids='-100111' WHERE id=2")
        await self.db.execute("UPDATE tariffs SET channel_ids='-100555,-100111' WHERE id=5")
        await self._buy('shared-bundle', tariff_id=5)
        await self.shop.replace_tariff_delivery(await self.shop.get_tariff(1), -100222,
                                                shared_url='https://t.me/+Rotated', actor=99)
        self.assertEqual((await self.shop.get_tariff(5))['channel_ids'], '-100555,-100111,-100222')
        grants = await self.shop.purchase_grants((await self.shop.purchases(101))[0]['id'])
        self.assertEqual({g['chat_id'] for g in grants}, {-100555, -100111, -100222})

    async def test_retired_grant_cannot_issue_link_or_approve_after_refund_is_cancelled(self):
        order = await self._buy('refund-cancelled')
        await self.db.execute('UPDATE orders SET refund_requested_at=? WHERE id=?', (now(), order['id']))
        await self.shop.replace_tariff_delivery(await self.shop.get_tariff(1), -100222,
                                                shared_url='https://t.me/+Rotated', actor=99)
        await self.db.execute('UPDATE orders SET refund_requested_at=NULL WHERE id=?', (order['id'],))
        grant = await self.db.read('SELECT * FROM grants WHERE chat_id=-100111')
        req = SimpleNamespace(chat=SimpleNamespace(id=-100111), from_user=SimpleNamespace(id=101),
                              approve=AsyncMock(), decline=AsyncMock())
        self.assertEqual(await self.access.on_join_request(req), 'denied')
        req.approve.assert_not_awaited()
        self.assertFalse(await self.shop.purchase_grants(grant['purchase_id']))
        bot = SimpleNamespace(create_chat_invite_link=AsyncMock(), send_message=AsyncMock())
        self.assertFalse(await self.access.refresh_user(bot, 101, grant['id']))
        await self.access.provision(bot)
        bot.create_chat_invite_link.assert_not_awaited()
        bot.send_message.assert_not_awaited()
