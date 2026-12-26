"""Regression tests for buyer paths, backup isolation, and manual access."""
import csv
import io
import sqlite3
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from aurora_bot.db import Database
from aurora_bot.analytics import record_screen_view
from aurora_bot.journey import (record_action, user_timeline, journey_summary, product_viewers,
                                callback_fields, campaign_tag, tracking_enabled, interaction_ref, product_journey_details)
from aurora_bot.db_export import full_backup, analysis_export, telegram_parts
from aurora_bot.handlers_admin import _grant_access, revoke_purchase
from aurora_bot.handlers_admin_journey import export_db
from aurora_bot.handlers_user import _render_tariff_view
from aurora_bot.service import Shop
from aurora_bot.access import AccessManager


class JourneyExportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)
        self.db=Database(str(self.path/'bot.sqlite3'))
        await self.db.init()
        self.shop=Shop(self.db)
        await self.db.register(123456789, 'secret_username', 'private_name', via_start=True)
        await self.db.execute("UPDATE tariffs SET channel_ids='', delivery_urls='[]',allow_no_channel=1 WHERE id=1")

    async def test_checkout_with_second_invoice_and_legacy_delivery_block(self):
        uid = 123456789
        await self.db.execute("UPDATE users SET promo_push_retry_at='9999-12-31' WHERE user_id=?", (uid,))
        for n, key in enumerate(('tariff', 'invoice', 'checkout', 'invoice')):
            await record_action(self.db, uid, key, kind='view', tariff_id=1,
                                occurred_at=f'2026-01-01T10:00:0{n}+00:00')
        details = await product_journey_details(self.db, 1, '')
        self.assertEqual(details['checkout_then_invoice'], 1)
        segment = await journey_summary(self.db, '', 'all', 'blocked')
        self.assertEqual(segment['totals']['users'], 1)

    async def test_journey_order_and_old_migration(self):
        uid=123456789
        await self.db.execute("INSERT INTO storefront_events(user_id,screen_key,tariff_id,viewed_at) VALUES(?, 'catalog',0,'2026-01-01T09:00:00+00:00')",(uid,))
        await self.db.init()
        await self.db.init()
        await record_action(self.db,uid,'start',tag='vip_a',dedup='start:1')
        await record_action(self.db,uid,'start',tag='vip_a',dedup='start:1')
        await record_screen_view(self.db,uid,'tariff',1,rub=190,stars=99)
        await record_screen_view(self.db,uid,'preview',1)
        await record_screen_view(self.db,uid,'accesses')
        await record_screen_view(self.db,uid,'tariff',1)
        token=tracking_enabled.set(False)
        try:
            await record_screen_view(self.db,uid,'tariff',1)
        finally:
            tracking_enabled.reset(token)
        events=await user_timeline(self.db,uid,0)
        self.assertEqual([e['event_key'] for e in events],['tariff','accesses','preview','tariff','start','catalog'])
        self.assertEqual(events[-1]['historical'],1)
        self.assertEqual(events[-3]['amount_rub'],190)
        result=await journey_summary(self.db,'','all','all')
        self.assertEqual(result['totals']['views'],5)
        self.assertEqual(result['products'][0]['cards'],2)
        self.assertEqual(result['tags'][0]['campaign_tag'],'vip_a')
        self.assertTrue(any(t['prev_key']=='accesses' and t['event_key']=='tariff' for t in result['transitions']))
        self.assertEqual((await product_viewers(self.db,1,'',0))[0]['user_id'],uid)
        self.assertIsNone(callback_fields('adm:give:123'))
        self.assertEqual(campaign_tag('g_123456'),'')
        self.assertEqual(campaign_tag('vip_a'),'vip_a')

    async def test_payment_neighbors_exclude_ambiguous_seconds(self):
        uid=123456789
        order=await self.shop.create_order(uid,1,'stars')
        await self.shop.settle(order['id'],'stars',charge_id='neighbor')
        await self.db.execute("UPDATE orders SET paid_at='2026-01-01T09:00:02+00:00' WHERE id=?",(order['id'],))
        for key,ts in [('tariff','2026-01-01T09:00:01.100000+00:00'),
                       ('checkout','2026-01-01T09:00:02.100000+00:00'),
                       ('accesses','2026-01-01T09:00:03.100000+00:00')]:
            await record_action(self.db,uid,key,kind='view',occurred_at=ts)
        result=await journey_summary(self.db,'','all','all')
        self.assertEqual({x['point']:x['event_key'] for x in result['payment_neighbors']},
                         {'before':'tariff','after':'accesses'})

    async def test_export_restores_every_table_and_omits_identifiers_from_analysis(self):
        await record_screen_view(self.db,123456789,'tariff',1,rub=190)
        await self.db.set_setting('secret_test','super-secret-value')
        restored=full_backup(self.db.path,self.path,'test')
        self.assertEqual(restored.read_bytes()[:16],b'SQLite format 3\x00')
        with closing(sqlite3.connect(restored)) as con:
            self.assertEqual(con.execute("SELECT value FROM settings WHERE key='secret_test'").fetchone()[0],'super-secret-value')
            self.assertEqual(con.execute("SELECT COUNT(*) FROM journey_events").fetchone()[0],1)
        archive=analysis_export(self.db.path,self.path,'test')
        with zipfile.ZipFile(archive) as z:
            combined=b''.join(z.read(n) for n in z.namelist())
            for secret in (b'super-secret-value',b'secret_username',b'private_name',b'123456789'):
                self.assertNotIn(secret,combined)
            user=next(csv.DictReader(io.StringIO(z.read('users.csv').decode())))
            event=next(csv.DictReader(io.StringIO(z.read('events.csv').decode())))
            self.assertEqual(user['customer'],event['customer'])
            self.assertIn('sessions.csv',z.namelist())
            self.assertIn('session_views.csv',z.namelist())
            self.assertIn('delivery.csv',z.namelist())

    async def test_grant_custom_duration_and_revoke_paid_without_refund(self):
        uid=123456789
        grant=await _grant_access(self.db,self.shop,NS(),uid,1,13,99)
        self.assertIsNotNone(grant['id'])
        p=await self.db.read('SELECT * FROM purchases WHERE id=?',(grant['id'],))
        self.assertIsNotNone(p['expires_at'])
        await self.db.register(222)
        order=await self.shop.create_order(222,1,'stars')
        await self.shop.settle(order['id'],'stars',charge_id='testpaid')
        paid=await self.db.read('SELECT * FROM purchases WHERE order_id=?',(order['id'],))
        call=NS(data=f"adm:revokeok:{paid['id']}",from_user=NS(id=99),answer=AsyncMock())
        with patch('aurora_bot.handlers_admin.screen',new_callable=AsyncMock):
            await revoke_purchase(call,self.db,AccessManager(self.db,self.shop))
        self.assertEqual((await self.db.read('SELECT revoked_by_admin FROM purchases WHERE id=?',(paid['id'],)))['revoked_by_admin'],1)
        self.assertEqual((await self.shop.order(order['id']))['status'],'paid')

    async def test_view_retries_and_session_breaks(self):
        uid=123456789
        token=interaction_ref.set('callback:retry-test')
        try:
            await record_screen_view(self.db,uid,'catalog')
            await record_screen_view(self.db,uid,'catalog')
        finally:
            interaction_ref.reset(token)
        self.assertEqual((await self.db.read("SELECT views_count FROM screen_views WHERE user_id=? AND screen_key='catalog'",(uid,)))['views_count'],1)
        self.assertEqual((await self.db.read("SELECT COUNT(*) AS n FROM journey_events WHERE user_id=?",(uid,)))['n'],1)
        for key,ts in [('catalog','2026-01-01T00:00:00+00:00'),('tariff','2026-01-01T00:10:00+00:00'),
                       ('preview','2026-01-01T00:41:00+00:00'),('tariff','2026-01-01T00:42:00+00:00')]:
            await record_action(self.db,uid,key,kind='view',tariff_id=1 if key!='catalog' else 0,occurred_at=ts)
        result=await journey_summary(self.db,'','all','all')
        self.assertEqual(result['session_stats']['sessions'],3)
        self.assertFalse(any(x['prev_key']=='tariff' and x['event_key']=='preview' for x in result['transitions']))

    async def test_payment_attribution_is_bounded_and_same_product(self):
        uid=123456789
        await self.db.register(222)
        for user in [uid,222]:
            order=await self.shop.create_order(user,1,'stars')
            await self.shop.settle(order['id'],'stars',charge_id=f'bounded-{user}')
            await self.db.execute("UPDATE orders SET paid_at='2026-01-02T09:00:00+00:00' WHERE id=?",(order['id'],))
        for user,product,ts in [(uid,1,'2026-01-02T08:59:00+00:00'),(222,1,'2026-01-01T00:00:00+00:00'),
                               (222,2,'2026-01-02T08:59:00+00:00')]:
            await record_action(self.db,user,'tariff',kind='view',tariff_id=product,occurred_at=ts)
        await record_action(self.db,uid,'accesses',kind='view',occurred_at='2026-01-03T09:00:00+00:00')
        result=await journey_summary(self.db,'','all','all')
        product={r['tariff_id']:r for r in result['products']}
        self.assertEqual(product[1]['card_users'],2)
        self.assertEqual(product[1]['paid_users'],1)
        self.assertEqual(product[2]['paid_users'],0)
        self.assertEqual(result['payment_total'],2)
        self.assertEqual(result['payment_coverage']['after'],0)

    async def test_order_reference_from_another_user_is_not_linked(self):
        await self.db.register(222)
        order=await self.shop.create_order(222,1,'stars')
        await record_action(self.db,123456789,'check',order_id=order['id'])
        evt=await self.db.read("SELECT order_id,tariff_id FROM journey_events WHERE event_key='check'")
        self.assertEqual(evt,{'order_id':'','tariff_id':0})

    async def test_large_plain_parts_roundtrip(self):
        path=self.path/'big.sqlite3'
        path.write_bytes(b'1234567890123456789')
        with patch('aurora_bot.db_export.TELEGRAM_FILE_BYTES',10),patch('aurora_bot.db_export.CHUNK_BYTES',8):
            parts=telegram_parts(path)
        self.assertEqual(len(parts),3)
        self.assertEqual(b''.join(p.read_bytes() for p in parts),path.read_bytes())

    async def test_ordered_product_funnel_and_return(self):
        uid=123456789
        for key,product,time,provider in [('preview',1,'00:00:00',''),('tariff',1,'00:01:00',''),
                                           ('catalog',0,'00:02:00',''),('tariff',1,'00:03:00',''),
                                           ('checkout',1,'00:04:00','stars'),('preview',1,'01:00:00','')]:
            await record_action(self.db,uid,key,kind='view',tariff_id=product,provider=provider,
                                occurred_at=f'2026-01-01T{time}+00:00')
        res=await product_journey_details(self.db,1,'')
        self.assertEqual(res['card_users'],1)
        self.assertEqual(res['after_preview'],0)
        self.assertEqual(res['after_checkout'],1)
        self.assertEqual(res['checkout_then_invoice'],1)
        self.assertEqual(res['returned_card'],1)

    async def test_plain_export_only_to_owner_private_chat(self):
        config=NS(admin_ids=frozenset({99}))
        def callback(uid,chat,type_):
            return NS(data='adm:export:full',from_user=NS(id=uid),
                      message=NS(chat=NS(id=chat,type=type_),answer=AsyncMock()),answer=AsyncMock())
        bot=NS(send_document=AsyncMock())
        await export_db(callback(77,77,'private'),self.db,config,bot)
        await export_db(callback(99,-123,'group'),self.db,config,bot)
        bot.send_document.assert_not_awaited()
        async def send(uid,part,**kwargs):
            self.assertEqual(uid,99)
            self.assertTrue(part.path.name.endswith('.sqlite3'))
            self.assertEqual(part.path.read_bytes()[:16],b'SQLite format 3\x00')
        bot.send_document=AsyncMock(side_effect=send)
        authorized=callback(99,99,'private')
        await export_db(authorized,self.db,config,bot)
        bot.send_document.assert_awaited_once()
        self.assertEqual((await self.db.read("SELECT subject FROM audit WHERE action='database_export'"))['subject'],'full_plain')

    async def test_price_snapshot_matches_displayed_upgrade_offer(self):
        uid=123456789
        t=await self.shop.get_tariff(1)
        offer=dict(tariff=t,rub=t['rub']-10,stars=t['stars']-1,kind='ULTRA',credit_rub=10,saved_rub=10)
        call=NS(from_user=NS(id=uid,username='u',full_name='Customer',is_bot=False),
                message=NS(),answer=AsyncMock())
        with patch.object(self.shop,'upgrade_offers',new=AsyncMock(return_value=[offer])), \
             patch('aurora_bot.handlers_user.send_section',new_callable=AsyncMock):
            await _render_tariff_view(call,self.shop,1,is_preview=False)
        e=await self.db.read("SELECT amount_rub,amount_stars FROM journey_events WHERE event_key='tariff' AND user_id=?",(uid,))
        self.assertEqual(e,{'amount_rub':offer['rub'],'amount_stars':offer['stars']})
