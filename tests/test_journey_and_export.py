"""Regression tests for buyer paths, backup isolation, and manual access."""
import csv
import gzip
import io
import sqlite3
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from cryptography.fernet import Fernet
from aurora_bot.db import Database
from aurora_bot.analytics import record_screen_view
from aurora_bot.journey import (record_action, user_timeline, journey_summary, product_viewers,
                                callback_fields, campaign_tag, tracking_enabled)
from aurora_bot.db_export import encrypted_backup, analysis_export
from aurora_bot.handlers_admin import _grant_access, revoke_purchase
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
        key=Fernet.generate_key()
        files=encrypted_backup(self.db.path,self.path,key.decode(),'test')
        data=gzip.decompress(b''.join(Fernet(key).decrypt(p.read_bytes()) for p in files))
        restored=self.path/'restored.sqlite3'
        restored.write_bytes(data)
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
