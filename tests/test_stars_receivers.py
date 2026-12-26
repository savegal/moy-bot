"""Comprehensive tests for separate Telegram Stars receivers, webhooks, analytics, and admin UI."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from aiogram.types import StarAmount, StarTransaction, StarTransactions, TransactionPartnerUser, User
from cryptography.fernet import Fernet

from aurora_bot.config import Config
from aurora_bot.db import Database, in_seconds, now
from aurora_bot.access import AccessManager
from aurora_bot.handlers_admin import (
    _LAST_USERS_CTX,
    order_details,
    payment_settings_screen,
    refund_confirmed,
    stats,
    user_details,
    user_list,
)
from aurora_bot.handlers_admin_stars import (
    stars_activate_ready,
    stars_add_finish,
    stars_add_start,
    stars_analytics_all,
    stars_card,
    stars_change_status,
    stars_diagnostics,
    stars_hub,
    stars_routing_screen,
    stars_toggle_rr_card,
    stars_transactions_page,
)
from aurora_bot.handlers_user import _stars_invoice_for_order, before_checkout, successful_stars, _open_pay_options
from aurora_bot.payments import Payments
from aurora_bot.server import make_app
from aurora_bot.service import Shop, ShopError
from aurora_bot.stars_analytics import (
    calculate_unit_economics,
    cohort_unit_economics,
    hold_estimate,
    receiver_metrics,
    record_star_transactions,
    sync_bot_ledger,
)
from aurora_bot.stars_receivers import ForeignWebhookError, StarsReceiverError, StarsReceivers
from aurora_bot.stars_security import TokenVault, check_vault_status, extract_bot_tokens, redact_secrets
from aurora_bot.workers import reconcile_stars

MAIN_ID = 100001
REC1_ID = 200001
REC2_ID = 300002
MAIN_TOKEN = f'{MAIN_ID}:AAHmainTokenSecretValueForTests12345'
REC1_TOKEN = f'{REC1_ID}:AAHreceiverOneSecretValueForTests123'
REC1_TOKEN_2 = f'{REC1_ID}:AAHreceiverOneNewSecretValueForTests9'
REC2_TOKEN = f'{REC2_ID}:AAHreceiverTwoSecretValueForTests456'


def _fake_bot(bot_id: int, username: str, *, webhook_url: str = '', balance: int = 500, txs=None):
    state = {'webhook_url': webhook_url, 'secret': None, 'allowed': [], 'drop_pending': None}
    tx_list = list(txs or [])

    async def set_webhook(**kw):
        state['webhook_url'] = kw.get('url', '')
        state['secret'] = kw.get('secret_token')
        state['allowed'] = list(kw.get('allowed_updates') or [])
        state['drop_pending'] = kw.get('drop_pending_updates')
        return True

    async def get_webhook_info(**_kw):
        return NS(
            url=state['webhook_url'],
            pending_update_count=0,
            last_error_message=None,
            allowed_updates=state['allowed'],
        )

    async def get_star_transactions(*, offset=0, limit=100, **_kw):
        return StarTransactions(transactions=tx_list[offset:offset + limit])

    bot = NS(
        id=bot_id,
        _state=state,
        _txs=tx_list,
        session=NS(close=AsyncMock()),
        get_me=AsyncMock(return_value=NS(id=bot_id, is_bot=True, username=username)),
        get_webhook_info=AsyncMock(side_effect=get_webhook_info),
        set_webhook=AsyncMock(side_effect=set_webhook),
        get_my_star_balance=AsyncMock(return_value=StarAmount(amount=balance, nanostar_amount=0)),
        get_star_transactions=AsyncMock(side_effect=get_star_transactions),
        create_invoice_link=AsyncMock(return_value=f'https://t.me/${username}_inv'),
        answer_pre_checkout_query=AsyncMock(return_value=True),
        refund_star_payment=AsyncMock(return_value=True),
        send_message=AsyncMock(return_value=NS(message_id=1)),
        get_chat=AsyncMock(return_value=NS(type='channel', username=None, active_usernames=None)),
        get_chat_member=AsyncMock(return_value=NS(status='administrator', can_invite_users=True, can_restrict_members=True)),
        create_chat_invite_link=AsyncMock(return_value=NS(invite_link=f'https://t.me/+inv_{bot_id}')),
    )
    return bot


def _tx_in(tx_id: str, user_id: int, amount: int, order_id: str, *, days_ago: int = 0, nanos: int = 0):
    dt = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return StarTransaction(
        id=tx_id,
        amount=amount,
        nanostar_amount=nanos,
        date=dt,
        source=TransactionPartnerUser(
            transaction_type='invoice_payment',
            user=User(id=user_id, is_bot=False, first_name='Buyer'),
            invoice_payload=order_id,
        ),
    )


def _tx_refund(tx_id: str, user_id: int, amount: int, order_id: str, *, days_ago: int = 0):
    dt = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return StarTransaction(
        id=tx_id,
        amount=amount,
        nanostar_amount=0,
        date=dt,
        receiver=TransactionPartnerUser(
            transaction_type='invoice_payment',
            user=User(id=user_id, is_bot=False, first_name='Buyer'),
            invoice_payload=order_id,
        ),
    )


class StarsReceiversTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, 'bot.sqlite3')
        self.key = Fernet.generate_key().decode()
        self.config = Config(
            MAIN_TOKEN,
            frozenset({99}),
            db_path=self.db_path,
            public_base_url='https://pay.example.com',
            stars_bot_key=self.key,
        )
        self.db = Database(self.db_path)
        await self.db.init()
        self.shop = Shop(self.db)
        self.access = AccessManager(self.db, self.shop)
        self.payments = Payments(self.config, self.shop)
        await self.db.execute("UPDATE tariffs SET duration_days=0, delivery_urls='[\"https://t.me/+ok1\"]' WHERE id=1")
        await self.db.execute("UPDATE tariffs SET duration_days=0, delivery_urls='[\"https://t.me/+ok2\"]' WHERE id=2")
        for uid in (101, 202, 303, 404, 505):
            await self.db.register(uid, f'u{uid}', f'User {uid}', via_start=True)

        self.main_bot = _fake_bot(MAIN_ID, 'aurora_main_bot', balance=1200)
        self.bots_by_token = {
            REC1_TOKEN: _fake_bot(REC1_ID, 'pay_one_bot', balance=6500),
            REC1_TOKEN_2: _fake_bot(REC1_ID, 'pay_one_bot', balance=6500),
            REC2_TOKEN: _fake_bot(REC2_ID, 'pay_two_bot', balance=3000),
        }
        self.receivers = StarsReceivers(
            self.config, self.db, self.shop,
            bot_factory=lambda tok: self.bots_by_token[tok],
        )
        self.receivers.set_main_bot_info(MAIN_ID, 'aurora_main_bot')

    async def asyncTearDown(self):
        await self.receivers.close()
        await self.payments.close()
        self.tmp.cleanup()

    def _call(self, data: str, uid: int = 99):
        return NS(
            data=data,
            bot=self.main_bot,
            from_user=NS(id=uid, username='admin', full_name='Admin'),
            message=NS(chat=NS(id=uid, type='private'), answer=AsyncMock(), edit_text=AsyncMock()),
            answer=AsyncMock(),
        )


class StarsReceiverLifecycleTests(StarsReceiversTestBase):
    async def test_main_only_when_no_linked_receivers(self):
        draft = await self.shop.create_order(101, 1, 'stars')
        self.assertEqual(draft['payment_bot_id'], 0)
        await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)
        self.assertFalse(await self.shop.claim_invoice(draft['id']))
        with self.assertRaises(ShopError):
            await self.shop.create_order(202, 1, 'stars')
        await self.db.set_setting('stars_allow_main_fallback', '1')
        with self.assertRaises(ShopError):
            await self.shop.create_order(202, 1, 'stars')
        await self.receivers.set_status(REC1_ID, 'active', actor_id=99)
        rec = await self.shop.create_order(202, 1, 'stars')
        self.assertEqual(rec['payment_bot_id'], REC1_ID)
        await self.receivers.set_status(REC1_ID, 'paused', actor_id=99)
        with self.assertRaises(ShopError):
            await self.shop.create_order(303, 1, 'stars')
        await self.receivers.set_status(REC1_ID, 'archived', actor_id=99)
        self.assertEqual((await self.shop.create_order(303, 1, 'stars'))['payment_bot_id'], 0)

    async def test_unissued_draft_reassigned_when_receiver_paused(self):
        await self.receivers.connect_receiver(REC1_TOKEN,actor_id=99)
        await self.receivers.set_status(REC1_ID,'active',actor_id=99)
        draft=await self.shop.create_order(101,1,'stars')
        await self.receivers.connect_receiver(REC2_TOKEN,actor_id=99)
        await self.receivers.set_status(REC2_ID,'active',actor_id=99)
        await self.receivers.set_status(REC1_ID,'paused',actor_id=99)
        await self.receivers.set_routing_mode('single',selected_bot_id=REC2_ID,actor_id=99)
        fresh=await self.shop.create_order(101,1,'stars')
        self.assertNotEqual(fresh['id'],draft['id'])
        self.assertEqual(fresh['payment_bot_id'],REC2_ID)
        self.assertEqual((await self.shop.order(draft['id']))['status'],'expired')

    async def test_external_methods_remain_reachable_without_stars_receiver(self):
        await self.receivers.connect_receiver(REC1_TOKEN,actor_id=99)  # reserve
        pay=NS(crypto_enabled=True,bank_checkout_provider=None,bank_min_rub=1,bank_max_rub=None)
        call=self._call('pay_options:1',uid=101)
        with patch('aurora_bot.handlers_user.send_section',new_callable=AsyncMock) as send:
            await _open_pay_options(call,self.main_bot,self.shop,self.db,1,payments=pay,stars_receivers=self.receivers)
        send.assert_awaited_once()
        markup=send.await_args.kwargs['markup']
        self.assertTrue(any(b.callback_data=='ext_pay:cryptopay:1' for row in markup.inline_keyboard for b in row))
        self.assertFalse(any(b.url and 't.me/$' in b.url for row in markup.inline_keyboard for b in row))
        self.assertEqual((await self.db.read("SELECT COUNT(*) AS n FROM orders WHERE user_id=101",()))['n'],0)
        event=await self.db.read("SELECT * FROM journey_events WHERE event_key='checkout' AND user_id=101")
        self.assertIsNotNone(event)
        self.assertIsNone(event['amount_stars'])

    async def test_connect_reserve_activate_pause_archive_and_secret_safety(self):
        log_buf: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record):
                log_buf.append(self.format(record))

        handler = Capture()
        logging.getLogger().addHandler(handler)
        try:
            rec = await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)
            self.assertEqual(rec['bot_id'], REC1_ID)
            self.assertEqual(rec['status'], 'reserve')
            self.assertEqual(rec['configured'], 1)
            self.assertNotEqual(rec['token_encrypted'], REC1_TOKEN)
            self.assertEqual(self.bots_by_token[REC1_TOKEN]._state['drop_pending'], False)
            self.assertEqual(
                self.bots_by_token[REC1_TOKEN]._state['allowed'],
                ['pre_checkout_query', 'message'],
            )
            self.assertEqual(
                self.bots_by_token[REC1_TOKEN]._state['webhook_url'],
                f'https://pay.example.com/webhooks/stars/{REC1_ID}',
            )

            # Duplicate bot_id rejected.
            with self.assertRaises(StarsReceiverError):
                await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)

            # Main bot cannot be connected as receiver.
            with self.assertRaises(StarsReceiverError):
                await self.receivers.connect_receiver(MAIN_TOKEN, actor_id=99)

            # Invalid token rejected without echoing secret.
            with self.assertRaises(StarsReceiverError):
                await self.receivers.connect_receiver('not-a-token', actor_id=99)

            # Activating first receiver switches routing mode from 'main' to 'single'.
            updated, switched = await self.receivers.set_status(REC1_ID, 'active', actor_id=99)
            self.assertTrue(switched)
            self.assertEqual(updated['status'], 'active')
            routing = await self.receivers.routing_settings()
            self.assertEqual(routing['mode'], 'single')
            self.assertEqual(routing['selected_bot_id'], REC1_ID)

            # Pausing & archiving never falls back to main bot implicitly.
            await self.receivers.set_status(REC1_ID, 'paused', actor_id=99)
            with self.assertRaises(ShopError):
                await self.shop.create_order(101, 1, 'stars')

            await self.receivers.set_status(REC1_ID, 'archived', actor_id=99)
            self.assertEqual((await self.receivers.get_receiver(REC1_ID))['status'], 'archived')

            # Audit log and logs contain zero plaintext tokens or webhook secrets.
            audit_rows = await self.db.read('SELECT action, subject FROM audit', many=True)
            audit_blob = str(audit_rows)
            log_blob = '\n'.join(log_buf)
            for secret in (REC1_TOKEN, rec['webhook_secret'], self.key):
                self.assertNotIn(secret, audit_blob)
                self.assertNotIn(secret, log_blob)
        finally:
            logging.getLogger().removeHandler(handler)

    async def test_foreign_webhook_not_overwritten_without_confirmation(self):
        self.bots_by_token[REC1_TOKEN] = _fake_bot(
            REC1_ID, 'pay_one_bot', webhook_url='https://other-service.example/hook',
        )
        with self.assertRaises(ForeignWebhookError) as ctx:
            await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)
        self.assertEqual(ctx.exception.existing_url, 'https://other-service.example/hook')
        rec = await self.receivers.get_receiver(REC1_ID)
        self.assertEqual(rec['configured'], 0)
        self.assertEqual(rec['last_error'], 'foreign_webhook')
        self.bots_by_token[REC1_TOKEN].set_webhook.assert_not_awaited()

        # After explicit confirmation, retry_webhook succeeds using encrypted stored token.
        confirmed = await self.receivers.retry_webhook(REC1_ID, actor_id=99, confirm_foreign_webhook=True)
        self.assertEqual(confirmed['configured'], 1)
        self.assertEqual(confirmed['last_error'], '')
        self.assertEqual(
            self.bots_by_token[REC1_TOKEN]._state['webhook_url'],
            f'https://pay.example.com/webhooks/stars/{REC1_ID}',
        )

    async def test_replace_token_enforces_same_bot_id(self):
        await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)
        old_secret = (await self.receivers.get_receiver(REC1_ID))['webhook_secret']

        # Wrong bot ID rejected.
        with self.assertRaises(StarsReceiverError):
            await self.receivers.replace_token(REC1_ID, REC2_TOKEN, actor_id=99)

        # Matching bot ID replaces encrypted token, rotates webhook secret, and closes old bot.
        old_bot = await self.receivers.get_bot(REC1_ID)
        replaced = await self.receivers.replace_token(REC1_ID, REC1_TOKEN_2, actor_id=99)
        self.assertNotEqual(replaced['webhook_secret'], old_secret)
        old_bot.session.close.assert_awaited()
        vault = TokenVault(self.key)
        self.assertEqual(vault.decrypt(replaced['token_encrypted']), REC1_TOKEN_2)

    async def test_missing_key_and_redaction_do_not_crash(self):
        status = check_vault_status('', '')
        self.assertFalse(status.ok)
        self.assertEqual(status.code, 'missing_key')
        cfg_no_key = Config(MAIN_TOKEN, frozenset({99}), db_path=self.db_path)
        mgr = StarsReceivers(cfg_no_key, self.db, self.shop)
        self.assertFalse(mgr.vault_status().ok)
        with self.assertRaises(StarsReceiverError):
            await mgr.connect_receiver(REC1_TOKEN, actor_id=99)
        self.assertNotIn('AAHreceiverOneSecret', redact_secrets(f'err {REC1_TOKEN}'))
        await mgr.close()


class StarsRoutingAndPaymentTests(StarsReceiversTestBase):
    async def _connect_both_active(self):
        await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)
        await self.receivers.connect_receiver(REC2_TOKEN, actor_id=99)
        await self.receivers.set_status(REC1_ID, 'active', actor_id=99)
        await self.receivers.set_status(REC2_ID, 'active', actor_id=99)

    async def test_round_robin_atomic_caps_and_pinned_order(self):
        await self._connect_both_active()
        await self.receivers.set_routing_mode('round_robin', actor_id=99)
        o1 = await self.shop.create_order(101, 1, 'stars')
        o2 = await self.shop.create_order(202, 1, 'stars')
        o3 = await self.shop.create_order(303, 1, 'stars')
        self.assertEqual({o1['payment_bot_id'], o2['payment_bot_id']}, {REC1_ID, REC2_ID})
        self.assertEqual(o3['payment_bot_id'], o1['payment_bot_id'])

        # Enforce daily cap atomically across concurrent checkouts.
        tariff_stars = (await self.shop.get_tariff(1))['stars']
        await self.receivers.set_daily_cap(REC1_ID, cap_stars=tariff_stars, cap_mode='issued', actor_id=99)
        await self.receivers.set_daily_cap(REC2_ID, cap_stars=tariff_stars * 2, cap_mode='issued', actor_id=99)
        await self.receivers.set_routing_mode('single', selected_bot_id=REC2_ID, actor_id=99)

        # Already-issued order stays pinned to REC1 even after switching routing to REC2.
        await self.shop.mark_invoice_sent(o1['id'], 'https://t.me/$pinned')
        await self.receivers.set_routing_mode('single', selected_bot_id=REC2_ID, actor_id=99)
        self.assertEqual((await self.shop.order(o1['id']))['payment_bot_id'], REC1_ID)

        # Exhaust REC2 cap concurrently — second order must fail cleanly without exceeding cap.
        results = await asyncio.gather(
            self.shop.create_order(404, 1, 'stars'),
            self.shop.create_order(505, 1, 'stars'),
            return_exceptions=True,
        )
        ok_orders = [r for r in results if isinstance(r, dict)]
        errors = [r for r in results if isinstance(r, ShopError)]
        self.assertEqual(len(ok_orders), 1)
        self.assertEqual(len(errors), 1)

        # Expiring unpaid order releases cap capacity automatically.
        await self.db.execute("UPDATE orders SET status='expired', expires_at=? WHERE id=?", (in_seconds(-60), ok_orders[0]['id']))
        retry_order = await self.shop.create_order(505, 1, 'stars')
        self.assertEqual(retry_order['payment_bot_id'], REC2_ID)

    async def test_invoice_link_uses_receiver_without_subscription_or_reassignment(self):
        await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)
        await self.receivers.set_status(REC1_ID, 'active', actor_id=99)
        order = await self.shop.create_order(101, 1, 'stars')
        self.assertEqual(order['payment_bot_id'], REC1_ID)

        url, _ = await _stars_invoice_for_order(
            self.main_bot, self.shop, self.db, order,
            stars_receivers=self.receivers, config=self.config,
        )
        self.assertEqual(url, 'https://t.me/$pay_one_bot_inv')
        self.main_bot.create_invoice_link.assert_not_awaited()
        rec_call = self.bots_by_token[REC1_TOKEN].create_invoice_link.await_args
        self.assertEqual(rec_call.kwargs['currency'], 'XTR')
        self.assertEqual(rec_call.kwargs['payload'], order['id'])
        self.assertNotIn('subscription_period', rec_call.kwargs)

        # Timeout on create_invoice_link does NOT reassign payment_bot_id.
        await self.receivers.connect_receiver(REC2_TOKEN, actor_id=99)
        await self.receivers.set_status(REC2_ID, 'active', actor_id=99)
        self.bots_by_token[REC1_TOKEN].create_invoice_link.side_effect = TimeoutError('net timeout')
        order2 = await self.shop.create_order(202, 1, 'stars')
        with self.assertRaises(TimeoutError):
            await _stars_invoice_for_order(
                self.main_bot, self.shop, self.db, order2,
                stars_receivers=self.receivers, config=self.config,
            )
        self.assertEqual((await self.shop.order(order2['id']))['payment_bot_id'], REC1_ID)

    async def test_unsent_main_draft_not_reused_after_switching_to_receiver(self):
        # Created while routing mode is 'main'.
        draft = await self.shop.create_order(101, 1, 'stars')
        self.assertEqual(draft['payment_bot_id'], 0)
        await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)
        await self.receivers.set_status(REC1_ID, 'active', actor_id=99)

        fresh = await self.shop.create_order(101, 1, 'stars')
        self.assertNotEqual(fresh['id'], draft['id'])
        self.assertEqual(fresh['payment_bot_id'], REC1_ID)

    async def test_upgrade_micro_offer_and_promo_work_on_receiver(self):
        await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)
        await self.receivers.set_status(REC1_ID, 'active', actor_id=99)

        # Promo order
        await self.db.execute("INSERT INTO promos(code, discount, max_uses, enabled) VALUES('STARS50', 50, 10, 1)")
        await self.shop.activate_promo(101, 'STARS50')
        p_ord = await self.shop.create_order(101, 1, 'stars')
        self.assertEqual(p_ord['payment_bot_id'], REC1_ID)
        self.assertEqual(p_ord['promo_code'], 'STARS50')
        self.assertTrue(await self.shop.settle_stars(p_ord['id'], 101, p_ord['amount_stars'], 'ch-p1', payment_bot_id=REC1_ID))

        # Upgrade order (enable delivery on flagship Ultra tariff #5)
        await self.db.execute("UPDATE tariffs SET duration_days=0, delivery_urls='[\"https://t.me/+ultra5\"]' WHERE id=5")
        up_ord = await self.shop.create_upgrade_order(101, 5, 'stars')
        self.assertEqual(up_ord['payment_bot_id'], REC1_ID)
        self.assertTrue(await self.shop.settle_stars(up_ord['id'], 101, up_ord['amount_stars'], 'ch-up1', payment_bot_id=REC1_ID))

        # Micro-offer order (use inactive tariff #6 with micro_offer=1)
        await self.db.set_setting('micro_offer_enabled', '1')
        await self.db.execute('UPDATE tariffs SET active=0, micro_offer=1 WHERE id=6')
        touch_id = await self.db.atomic(
            lambda con: con.execute(
                "INSERT INTO campaign_touches(user_id,campaign,prepared_at,sent_at) VALUES(202,'micro_offer',?,?)",
                (now(), now()),
            ).lastrowid
        )
        terms = '{"id":6,"title":"Micro","description":"","rub":100,"stars":50,"duration_days":0,"channel_ids":"","delivery_urls":"[\\"https://t.me/+micro\\"]"}'
        await self.db.execute(
            'INSERT INTO micro_offers(user_id,touch_id,tariff_id,terms,expires_at) VALUES(202,?,6,?,?)',
            (touch_id, terms, in_seconds(3600)),
        )
        m_ord = await self.shop.create_micro_order(202, touch_id, 'stars')
        self.assertEqual(m_ord['payment_bot_id'], REC1_ID)
        self.assertTrue(await self.shop.settle_stars(m_ord['id'], 202, m_ord['amount_stars'], 'ch-m1', payment_bot_id=REC1_ID))

    async def test_webhook_auth_isolation_idempotency_pause_delivery_and_503_retry(self):
        await self._connect_both_active()
        secret1 = (await self.receivers.get_receiver(REC1_ID))['webhook_secret']
        order = await self.shop.create_order(101, 1, 'stars')
        self.assertEqual(order['payment_bot_id'], REC1_ID)

        app = make_app(
            self.config, self.shop, self.payments,
            stars_receivers=self.receivers, main_bot=self.main_bot, access=self.access,
        )
        async with TestClient(TestServer(app)) as client:
            # Missing/wrong secret -> 401; unknown bot -> 404; invalid JSON update -> 400.
            resp = await client.post(f'/webhooks/stars/{REC1_ID}', json={'update_id': 1})
            self.assertEqual(resp.status, 401)
            resp = await client.post(
                f'/webhooks/stars/{REC1_ID}', json={'update_id': 1},
                headers={'X-Telegram-Bot-Api-Secret-Token': 'wrong'},
            )
            self.assertEqual(resp.status, 401)
            resp = await client.post(
                '/webhooks/stars/999999', json={'update_id': 1},
                headers={'X-Telegram-Bot-Api-Secret-Token': secret1},
            )
            self.assertEqual(resp.status, 404)
            resp = await client.post(
                f'/webhooks/stars/{REC1_ID}', json={'bad': True},
                headers={'X-Telegram-Bot-Api-Secret-Token': secret1},
            )
            self.assertEqual(resp.status, 400)

            # Pre-checkout from WRONG receiver (REC2) must reject!
            secret2 = (await self.receivers.get_receiver(REC2_ID))['webhook_secret']
            bad_pcq = {
                'update_id': 10,
                'pre_checkout_query': {
                    'id': 'pcq-wrong-bot', 'from': {'id': 101, 'is_bot': False, 'first_name': 'U'},
                    'currency': 'XTR', 'total_amount': order['amount_stars'],
                    'invoice_payload': order['id'],
                },
            }
            resp = await client.post(
                f'/webhooks/stars/{REC2_ID}', json=bad_pcq,
                headers={'X-Telegram-Bot-Api-Secret-Token': secret2},
            )
            self.assertEqual(resp.status, 200)
            self.assertFalse(self.bots_by_token[REC2_TOKEN].answer_pre_checkout_query.await_args.kwargs['ok'])

            # Pre-checkout from correct receiver (REC1) approves using REC1 token.
            good_pcq = {
                'update_id': 11,
                'pre_checkout_query': {
                    'id': 'pcq-ok', 'from': {'id': 101, 'is_bot': False, 'first_name': 'U'},
                    'currency': 'XTR', 'total_amount': order['amount_stars'],
                    'invoice_payload': order['id'],
                },
            }
            resp = await client.post(
                f'/webhooks/stars/{REC1_ID}', json=good_pcq,
                headers={'X-Telegram-Bot-Api-Secret-Token': secret1},
            )
            self.assertEqual(resp.status, 200)
            self.assertTrue(self.bots_by_token[REC1_TOKEN].answer_pre_checkout_query.await_args.kwargs['ok'])

            # Pause receiver AFTER invoice issued; payment still settles & delivers via MAIN bot!
            await self.receivers.set_status(REC1_ID, 'paused', actor_id=99)

            # Wrong receiver successful_payment must NOT settle or grant access, records anomaly.
            bad_pay = {
                'update_id': 20,
                'message': {
                    'message_id': 1, 'date': int(datetime.now(timezone.utc).timestamp()),
                    'chat': {'id': 101, 'type': 'private'},
                    'from': {'id': 101, 'is_bot': False, 'first_name': 'U'},
                    'successful_payment': {
                        'currency': 'XTR', 'total_amount': order['amount_stars'],
                        'invoice_payload': order['id'],
                        'telegram_payment_charge_id': 'shared-chg-1',
                        'provider_payment_charge_id': 'prov-1',
                    },
                },
            }
            resp = await client.post(
                f'/webhooks/stars/{REC2_ID}', json=bad_pay,
                headers={'X-Telegram-Bot-Api-Secret-Token': secret2},
            )
            self.assertEqual(resp.status, 200)
            self.assertEqual((await self.shop.order(order['id']))['status'], 'pending')
            anomalies = await self.db.read('SELECT * FROM stars_payment_anomalies', many=True)
            self.assertEqual(len(anomalies), 1)

            # Transient DB failure during successful_payment returns 503 for retry.
            good_pay = {**bad_pay, 'update_id': 21}
            with patch.object(self.shop, 'settle_stars', new=AsyncMock(side_effect=sqlite3.OperationalError('locked'))):
                resp = await client.post(
                    f'/webhooks/stars/{REC1_ID}', json=good_pay,
                    headers={'X-Telegram-Bot-Api-Secret-Token': secret1},
                )
                self.assertEqual(resp.status, 503)

            # Retry succeeds and delivers via MAIN bot (receiver bot never sends access card).
            resp = await client.post(
                f'/webhooks/stars/{REC1_ID}', json=good_pay,
                headers={'X-Telegram-Bot-Api-Secret-Token': secret1},
            )
            self.assertEqual(resp.status, 200)
            # Duplicate update_id does not duplicate purchase.
            resp = await client.post(
                f'/webhooks/stars/{REC1_ID}', json=good_pay,
                headers={'X-Telegram-Bot-Api-Secret-Token': secret1},
            )
            self.assertEqual(resp.status, 200)
            await asyncio.sleep(0.1)
            self.assertEqual((await self.shop.order(order['id']))['status'], 'paid')
            self.assertEqual(len(await self.shop.purchases(101)), 1)
            self.main_bot.send_message.assert_awaited()

            # Same charge_id on REC2 order does NOT collide thanks to (provider, payment_bot_id, charge_id)!
            await self.receivers.set_routing_mode('single', selected_bot_id=REC2_ID, actor_id=99)
            order2 = await self.shop.create_order(202, 1, 'stars')
            self.assertTrue(
                await self.shop.settle_stars(order2['id'], 202, order2['amount_stars'], 'shared-chg-1', payment_bot_id=REC2_ID)
            )

            # /paysupport creates shared ticket notified via main bot.
            ps_cmd = {
                'update_id': 30,
                'message': {
                    'message_id': 2, 'date': int(datetime.now(timezone.utc).timestamp()),
                    'chat': {'id': 303, 'type': 'private'},
                    'from': {'id': 303, 'is_bot': False, 'first_name': 'Helper'},
                    'text': '/paysupport',
                },
            }
            ps_body = {
                'update_id': 31,
                'message': {
                    'message_id': 3, 'date': int(datetime.now(timezone.utc).timestamp()),
                    'chat': {'id': 303, 'type': 'private'},
                    'from': {'id': 303, 'is_bot': False, 'first_name': 'Helper'},
                    'text': 'Вопрос по оплате заказа',
                },
            }
            await client.post(f'/webhooks/stars/{REC1_ID}', json=ps_cmd, headers={'X-Telegram-Bot-Api-Secret-Token': secret1})
            await client.post(f'/webhooks/stars/{REC1_ID}', json=ps_body, headers={'X-Telegram-Bot-Api-Secret-Token': secret1})
            ticket = await self.db.read('SELECT * FROM payment_support_tickets WHERE user_id=303')
            self.assertIsNotNone(ticket)
            self.assertEqual(ticket['source_bot_id'], REC1_ID)

    async def test_historical_main_bot_and_refund_routing(self):
        # Historical main-bot order created before activating receiver.
        main_ord = await self.shop.create_order(101, 1, 'stars')
        self.assertEqual(main_ord['payment_bot_id'], 0)
        await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)
        await self.receivers.set_status(REC1_ID, 'active', actor_id=99)
        rec_ord = await self.shop.create_order(202, 1, 'stars')
        self.assertEqual(rec_ord['payment_bot_id'], REC1_ID)

        # Historical order still authorizes and settles on main bot (bot_id=0).
        pcq = NS(currency='XTR', invoice_payload=main_ord['id'], from_user=NS(id=101),
                 total_amount=main_ord['amount_stars'], id='q-main', answer=AsyncMock())
        await before_checkout(pcq, self.shop, self.main_bot)
        self.assertTrue(pcq.answer.await_args.kwargs['ok'])
        msg = NS(
            from_user=NS(id=101), date=datetime.now(timezone.utc), bot=self.main_bot,
            answer=AsyncMock(),
            successful_payment=NS(
                currency='XTR', invoice_payload=main_ord['id'],
                total_amount=main_ord['amount_stars'], telegram_payment_charge_id='chg-main-hist',
            ),
        )
        await successful_stars(msg, self.shop, self.config, self.access)
        self.assertEqual((await self.shop.order(main_ord['id']))['status'], 'paid')

        # Settle receiver order, then switch active routing to REC2 and pause REC1.
        await self.shop.settle_stars(rec_ord['id'], 202, rec_ord['amount_stars'], 'chg-rec1', payment_bot_id=REC1_ID)
        await self.receivers.connect_receiver(REC2_TOKEN, actor_id=99)
        await self.receivers.set_status(REC2_ID, 'active', actor_id=99)
        await self.receivers.set_routing_mode('single', selected_bot_id=REC2_ID, actor_id=99)
        await self.receivers.set_status(REC1_ID, 'paused', actor_id=99)

        # Refund MUST call REC1's bot, NEVER main_bot or REC2!
        await refund_confirmed(
            self._call(f"adm:refundok:{rec_ord['id']}"), self.shop, self.db, self.main_bot,
            stars_receivers=self.receivers,
        )
        self.bots_by_token[REC1_TOKEN].refund_star_payment.assert_awaited_once_with(202, 'chg-rec1', request_timeout=10)
        self.bots_by_token[REC2_TOKEN].refund_star_payment.assert_not_awaited()
        self.main_bot.refund_star_payment.assert_not_awaited()
        self.assertEqual((await self.shop.order(rec_ord['id']))['status'], 'refunded')


class StarsAnalyticsReconcileAndAdminTests(StarsReceiversTestBase):
    async def test_refund_inbox_isolation_separate_cursors_and_reversal_log(self):
        main_ord = await self.shop.create_order(202, 1, 'stars')
        await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)
        await self.receivers.set_status(REC1_ID, 'active', actor_id=99)
        rec_ord = await self.shop.create_order(101, 1, 'stars')
        # Refund arrives for REC1 BEFORE successful_payment.
        self.assertFalse(await self.shop.refund_stars('early-chg', rec_ord['amount_stars'], user_id=101, payment_bot_id=REC1_ID))
        # A main-bot (bot_id=0) order with same charge_id must NOT be affected by REC1's refund inbox!
        self.assertTrue(await self.shop.settle_stars(main_ord['id'], 202, main_ord['amount_stars'], 'early-chg', payment_bot_id=0))
        # Settling REC1 order consumes REC1's refund inbox and marks it refunded!
        self.assertFalse(await self.shop.settle_stars(rec_ord['id'], 101, rec_ord['amount_stars'], 'early-chg', payment_bot_id=REC1_ID))
        self.assertEqual((await self.shop.order(rec_ord['id']))['status'], 'refunded')

        # Lost webhook recovered via per-bot reconcile_stars cursors.
        await self.receivers.set_routing_mode('single', selected_bot_id=REC1_ID, actor_id=99)
        lost_ord = await self.shop.create_order(303, 1, 'stars')
        self.bots_by_token[REC1_TOKEN]._txs.extend([
            _tx_in('dup-tx', 303, lost_ord['amount_stars'], lost_ord['id'], days_ago=1),
            _tx_refund('dup-tx', 303, 10, '', days_ago=1),  # Same tx_id, opposite direction!
        ])
        self.main_bot._txs.extend([_tx_in(f'm-{i}', 101, 1, f'u-{i}') for i in range(95)])
        await reconcile_stars(self.main_bot, self.db, self.shop, self.receivers)
        self.assertEqual((await self.shop.order(lost_ord['id']))['status'], 'paid')
        self.assertGreater(int((await self.db.setting('stars_ledger_offset'))['value']), 0)
        rec_state = await self.db.read('SELECT * FROM stars_sync_state WHERE bot_id=?', (REC1_ID,))
        self.assertEqual(rec_state['ledger_offset'], 0)
        # Same tx_id recorded distinctly by (bot_id, tx_id, direction, tx_type).
        tx_rows = await self.db.read('SELECT * FROM stars_transaction_log WHERE bot_id=? AND tx_id=?', (REC1_ID, 'dup-tx'), many=True)
        self.assertEqual({r['direction'] for r in tx_rows}, {'in', 'out'})

        # Unavailable API keeps last successful balance marked as stale.
        old_bal = rec_state['balance_stars']
        self.bots_by_token[REC1_TOKEN].get_star_transactions.side_effect = TimeoutError('down')
        res = await sync_bot_ledger(self.bots_by_token[REC1_TOKEN], self.db, self.shop, bot_id=REC1_ID)
        self.assertFalse(res['ok'])
        est = await hold_estimate(self.db, REC1_ID)
        self.assertTrue(est['stale'])
        self.assertEqual(est['total_stars'], old_bal)

    async def test_multi_tick_receiver_sync_finishes_after_restart_without_skipping_pages(self):
        txs = [_tx_in(f'tx{i}', 101, 1, '') for i in range(145)]
        bot = _fake_bot(REC1_ID, 'receiver', txs=txs, balance=len(txs))
        first = await sync_bot_ledger(bot, self.db, self.shop, bot_id=REC1_ID, max_pages=1)
        self.assertFalse(first['history_complete'])
        self.assertEqual(first['next_offset'], 80)
        restarted = Database(self.db.path)
        await restarted.init()
        second = await sync_bot_ledger(bot, restarted, Shop(restarted), bot_id=REC1_ID, max_pages=1)
        self.assertTrue(second['history_complete'])
        self.assertTrue((await hold_estimate(restarted, REC1_ID))['enough_data'])
        self.assertEqual((await restarted.read('SELECT COUNT(*) AS n FROM stars_transaction_log'))['n'], 145)

    async def test_ledger_write_failure_does_not_lose_payment_or_advance_cursor(self):
        order = await self.shop.create_order(101, 1, 'stars')
        txs = [_tx_in('lost-log', 101, order['amount_stars'], order['id'])]
        txs.extend(_tx_in(f't{i}', 101, 1, '') for i in range(94))
        bot = _fake_bot(MAIN_ID, 'main', txs=txs)
        with patch('aurora_bot.stars_analytics.record_star_transactions', side_effect=RuntimeError('busy')):
            failed = await sync_bot_ledger(bot, self.db, self.shop)
        self.assertEqual((await self.shop.order(order['id']))['status'], 'paid')
        self.assertFalse(failed['ok'])
        self.assertEqual((await self.db.setting('stars_ledger_offset'))['value'], '0')
        retried = await sync_bot_ledger(bot, self.db, self.shop)
        self.assertTrue(retried['history_complete'])
        self.assertEqual((await self.db.read('SELECT COUNT(*) AS n FROM stars_transaction_log'))['n'], 95)
        self.assertEqual(len(await self.shop.purchases(101)), 1)

    async def test_test_receipts_are_excluded_from_sales_but_stay_in_transaction_ledger(self):
        from aurora_bot.stars_analytics import receiver_window_totals

        real = await self.shop.create_order(101, 1, 'stars')
        test = await self.shop.create_order(202, 1, 'stars')
        await self.db.execute('UPDATE orders SET is_test=1 WHERE id=?', (test['id'],))
        self.main_bot._txs.extend([_tx_in(o['id'], o['user_id'], o['amount_stars'], o['id']) for o in (real, test)])
        await reconcile_stars(self.main_bot, self.db, self.shop)
        self.assertEqual((await self.db.read('SELECT COUNT(*) AS n FROM stars_transaction_log'))['n'], 2)
        for bid in (None, 0):
            metrics = await receiver_metrics(self.db, bid)
            self.assertEqual((metrics['paid_orders'], metrics['issued_invoices'], metrics['gross_stars']),
                             (1, 1, real['amount_stars']))
        self.assertEqual((await receiver_window_totals(self.db, 0))['d7_orders'], 1)
        await self.shop.refund_stars(test['id'], test['amount_stars'])
        self.assertEqual((await receiver_metrics(self.db, 0))['refunded_orders'], 0)

    async def test_hold_estimate_nanostars_and_insufficient_data(self):
        await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)
        # Before full history sync, returns insufficient data.
        est_empty = await hold_estimate(self.db, REC1_ID)
        self.assertFalse(est_empty['enough_data'])
        self.assertIn('Недостаточно данных', est_empty['reason'])

        await self.db.execute(
            "UPDATE stars_sync_state SET history_complete=1, balance_stars=1000, balance_nanos=0 WHERE bot_id=?",
            (REC1_ID,),
        )
        await record_star_transactions(self.db, REC1_ID, [
            _tx_in('old-in', 101, 600, 'o1', days_ago=30),
            _tx_in('new-in', 202, 400, 'o2', days_ago=5),
            _tx_in('ref-in', 303, 150, 'o3', days_ago=3),
            _tx_refund('ref-out', 303, 150, 'o3', days_ago=2),
        ])
        est = await hold_estimate(self.db, REC1_ID)
        self.assertTrue(est['enough_data'])
        self.assertEqual(est['hold_est'], 400)
        self.assertEqual(est['available_est'], 600)
        self.assertEqual(len(est['unlock_schedule']), 1)

    async def test_unit_economics_cohort_isolation(self):
        self.assertEqual(
            calculate_unit_economics(1000.0, 0, 0),
            {'arpu': None, 'arppu': None, 'conversion': None},
        )
        self.assertEqual(
            calculate_unit_economics(1000.0, 100, 10),
            {'arpu': 10.0, 'arppu': 100.0, 'conversion': 10.0},
        )
        # Old user (started 40 days ago) pays TODAY -> must NOT enter 7-day cohort ARPU!
        await self.db.register(801, 'old_u', 'Old', via_start=True)
        await self.db.execute('UPDATE users SET first_start_at=?, created_at=? WHERE user_id=801',
                              (in_seconds(-40 * 86400), in_seconds(-40 * 86400)))
        o_old = await self.shop.create_order(801, 1, 'stars')
        await self.shop.settle_stars(o_old['id'], 801, o_old['amount_stars'], 'old-pay')

        # 2 new users in 7-day cohort; only 1 buys; 1 refunded; 1 admin grant.
        await self.db.execute('UPDATE users SET first_start_at=? WHERE user_id IN (101, 202, 303, 404, 505)', (in_seconds(-40 * 86400),))
        await self.db.register(901, 'new1', 'New1', via_start=True)
        await self.db.register(902, 'new2', 'New2', via_start=True)
        o_new = await self.shop.create_order(901, 1, 'cryptopay')
        await self.shop.set_external(o_new['id'], 'cryptopay', 'ext-901', 'https://pay.test/901')
        await self.shop.settle(o_new['id'], 'cryptopay', external_id='ext-901')
        o_adm = await self.shop.create_order(902, 1, 'admin')
        await self.shop.settle(o_adm['id'], 'admin')
        o_ref = await self.shop.create_order(902, 2, 'stars')
        await self.shop.settle_stars(o_ref['id'], 902, o_ref['amount_stars'], 'ref-902')
        await self.shop.refund_stars('ref-902', o_ref['amount_stars'], user_id=902, order_id=o_ref['id'])

        ue = await cohort_unit_economics(self.db, 7, source='all')
        self.assertEqual(ue['users'], 2)
        self.assertEqual(ue['buyers'], 1)
        self.assertEqual(ue['conversion'], 50.0)
        self.assertIsNotNone(ue['arpu'])
        self.assertAlmostEqual(ue['arppu'], ue['net_income_rub'], places=2)
        self.assertAlmostEqual(ue['arpu'], round(ue['net_income_rub'] / 2, 2), places=2)

    async def test_admin_screens_filters_and_refresh_context(self):
        await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)
        await self.receivers.set_status(REC1_ID, 'active', actor_id=99)
        o = await self.shop.create_order(101, 1, 'stars')
        await self.shop.settle_stars(o['id'], 101, o['amount_stars'], 'adm-chg', payment_bot_id=REC1_ID)
        await self.shop.create_order(202, 1, 'stars')  # pending unpaid
        await self.db.execute("UPDATE orders SET invoice_sent_at=? WHERE user_id=202", (now(),))

        with patch('aurora_bot.handlers_admin.screen', new_callable=AsyncMock) as adm_scr, \
             patch('aurora_bot.handlers_admin_stars.screen', new_callable=AsyncMock) as st_scr:
            await payment_settings_screen(self._call('adm:payments'), self.db, self.payments)
            self.assertIn('adm:stars', str(adm_scr.await_args.kwargs['reply_markup']))

            await stars_hub(self._call('adm:stars'), self.db, self.receivers)
            self.assertIn('@pay_one_bot', st_scr.await_args.args[1])

            await stars_card(self._call(f'adm:stars:card:{REC1_ID}'), self.db, self.receivers)
            self.assertIn(str(REC1_ID), st_scr.await_args.args[1])

            with patch.object(self.receivers, 'probe_public_health', new=AsyncMock(return_value=(True, '200 OK'))):
                await stars_diagnostics(self._call(f'adm:stars:diag:{REC1_ID}'), self.receivers)
            self.assertIn('getMe API', st_scr.await_args.args[1])
            self.assertIn('Публичный /health', st_scr.await_args.args[1])
            self.assertIn('Updates (pre_checkout)', st_scr.await_args.args[1])

            await stars_transactions_page(self._call(f'adm:stars:tx:{REC1_ID}:0'), self.db, self.receivers)
            await stars_analytics_all(self._call('adm:stars:an:7'), self.db, self.receivers)
            await stars_change_status(self._call(f'adm:stars:st:{REC1_ID}:paused'), self.db, self.receivers)

            await stats(self._call('adm:stats:7:all'), self.db, self.shop)
            self.assertIn('ARPU', adm_scr.await_args.args[1])
            self.assertIn('ARPPU', adm_scr.await_args.args[1])

            # Expanded filters + context preservation.
            await user_list(self._call('adm:users:buyers:0'), self.db)
            buyer_cbs = {b.callback_data for r in adm_scr.await_args.kwargs['reply_markup'].inline_keyboard
                         for b in r if b.callback_data and b.callback_data.startswith('adm:user:')}
            self.assertEqual(buyer_cbs, {'adm:user:101'})
            self.assertEqual(_LAST_USERS_CTX[99], ('buyers', 0))

            await user_list(self._call('adm:users:unpaid:0'), self.db)
            unpaid_cbs = {b.callback_data for r in adm_scr.await_args.kwargs['reply_markup'].inline_keyboard
                          for b in r if b.callback_data and b.callback_data.startswith('adm:user:')}
            self.assertEqual(unpaid_cbs, {'adm:user:202'})

            u101 = await self.db.read('SELECT * FROM users WHERE user_id=101')
            await user_details(self._call('adm:user:101'), self.db, u101)
            card_text = adm_scr.await_args.args[1]
            self.assertIn('@pay_one_bot', card_text)
            self.assertIn('adm:users:unpaid:0', str(adm_scr.await_args.kwargs['reply_markup']))
            self.assertIn('adm:user:101', str(adm_scr.await_args.kwargs['reply_markup']))

            await order_details(self._call(f"adm:order:{o['id']}"), self.db, await self.shop.order(o['id']))
            self.assertIn('@pay_one_bot', adm_scr.await_args.args[1])

            m = await receiver_metrics(self.db, REC1_ID, days=7)
            self.assertEqual(m['paid_orders'], 1)
            self.assertEqual(m['unique_buyers'], 1)

    async def test_legacy_v35_migration_and_idempotent_init(self):
        old_path = os.path.join(self.tmp.name, 'legacy_v35.sqlite3')
        seed_db = Database(old_path)
        await seed_db.init()
        await seed_db.execute("UPDATE tariffs SET duration_days=0, delivery_urls='[\"https://t.me/+old\"]' WHERE id=1")
        await seed_db.register(101, 'olduser', 'Old User', via_start=True)
        old_order = await Shop(seed_db).create_order(101, 1, 'stars')
        await Shop(seed_db).settle_stars(old_order['id'], 101, old_order['amount_stars'], 'hist-chg')

        # Revert DB precisely to pre-v36 shape while keeping historical order and refund inbox data.
        con = sqlite3.connect(old_path)
        con.executescript(
            """DROP TABLE IF EXISTS stars_receivers;
               DROP TABLE IF EXISTS stars_sync_state;
               DROP TABLE IF EXISTS stars_transaction_log;
               DROP TABLE IF EXISTS stars_incoming_updates;
               DROP TABLE IF EXISTS stars_payment_anomalies;
               DROP INDEX IF EXISTS orders_stars_bot_created;
               DROP INDEX IF EXISTS orders_stars_bot_paid;
               DROP INDEX IF EXISTS orders_user_status;
               DROP INDEX IF EXISTS users_last_seen;
               DROP INDEX IF EXISTS users_created_at;
               DROP INDEX IF EXISTS users_first_start_src;
               DROP INDEX IF EXISTS orders_charge_unique;
               DROP TABLE stars_refund_inbox;
               CREATE TABLE stars_refund_inbox(charge_id TEXT PRIMARY KEY, amount INTEGER NOT NULL, user_id INTEGER);
               INSERT INTO stars_refund_inbox VALUES('legacy-ref', 50, 101);
               ALTER TABLE orders DROP COLUMN payment_bot_id;
               ALTER TABLE payment_support_tickets DROP COLUMN source_bot_id;
               CREATE UNIQUE INDEX orders_charge_unique ON orders(provider, charge_id) WHERE charge_id != '';
               PRAGMA user_version=35;"""
        )
        con.commit()
        con.close()

        migrated = Database(old_path)
        await migrated.init()
        await migrated.init()  # Second init must stay idempotent.
        row = await migrated.read("SELECT * FROM stars_refund_inbox WHERE charge_id='legacy-ref'")
        self.assertEqual(row['bot_id'], 0)
        self.assertEqual(row['amount'], 50)
        hist = await migrated.read('SELECT payment_bot_id, status, charge_id FROM orders WHERE id=?', (old_order['id'],))
        self.assertEqual(hist['payment_bot_id'], 0)
        self.assertEqual(hist['status'], 'paid')
        self.assertEqual(hist['charge_id'], 'hist-chg')
        version = await migrated.read('PRAGMA user_version')
        self.assertEqual(next(iter(version.values())), 35)
        idx = await migrated.read("SELECT sql FROM sqlite_master WHERE type='index' AND name='orders_charge_unique'")
        self.assertIn('payment_bot_id', idx['sql'])


class StarsUpgradeFlowTests(StarsReceiversTestBase):
    def _extra_token(self, bot_id: int, suffix: str) -> str:
        return f'{bot_id}:AAHtestToken{suffix}SecretValue1234567890'

    def _msg(self, text: str, uid: int = 99, message_id: int = 777):
        return NS(
            text=text,
            chat=NS(id=uid, type='private'),
            from_user=NS(id=uid, username='admin', full_name='Admin'),
            message_id=message_id,
            answer=AsyncMock(),
        )

    def test_extract_bot_tokens_lists_forwarded_dedupe_and_limit(self):
        t1 = self._extra_token(410001, 'One')
        t2 = self._extra_token(410002, 'Two')
        t1_dup = self._extra_token(410001, 'OneDup')
        raw = (
            'Done! Congratulations on your new bot.\n'
            f'Use this token to access the HTTP API:\n{t1}\n'
            f'bad:short, {t2}, {t1_dup}, not_a_token\n'
        )
        self.assertEqual(extract_bot_tokens(raw), [t1, t2])
        self.assertEqual(extract_bot_tokens(t1), [t1])
        self.assertEqual(extract_bot_tokens('no tokens here 123:abc'), [])

        twelve = '\n'.join(self._extra_token(420000 + i, f'Bot{i:02d}') for i in range(12))
        capped = extract_bot_tokens(twelve, limit=10)
        self.assertEqual(len(capped), 10)
        self.assertTrue(capped[0].startswith('420000:'))
        self.assertTrue(capped[-1].startswith('420009:'))

    async def test_add_start_renders_setup_checklist_and_ready_prompt(self):
        state = NS(set_state=AsyncMock(), clear=AsyncMock())

        # Missing STARS_BOT_KEY shows setup checklist with Fernet command (not a vanishing alert).
        cfg_no_key = Config(MAIN_TOKEN, frozenset({99}), db_path=self.db_path, public_base_url='https://pay.example.com')
        mgr_no_key = StarsReceivers(cfg_no_key, self.db, self.shop)
        try:
            with patch.object(mgr_no_key, 'probe_public_health', new=AsyncMock(return_value=(True, '200 OK'))), \
                 patch('aurora_bot.handlers_admin_stars.screen', new_callable=AsyncMock) as st_scr:
                call = self._call('adm:stars:add')
                await stars_add_start(call, state, mgr_no_key)
                call.answer.assert_awaited_once_with()
                state.set_state.assert_not_awaited()
                text = st_scr.await_args.args[1]
                rich = st_scr.await_args.kwargs['rich_html']
                self.assertIn('Подготовка сервера', text)
                self.assertIn('Fernet.generate_key()', text)
                self.assertIn('Fernet.generate_key()', rich)
                self.assertIn('adm:stars:add', str(st_scr.await_args.kwargs['reply_markup']))
        finally:
            await mgr_no_key.close()

        # Missing PUBLIC_BASE_URL shows checklist without calling probe_public_health.
        cfg_no_url = Config(MAIN_TOKEN, frozenset({99}), db_path=self.db_path, stars_bot_key=self.key)
        mgr_no_url = StarsReceivers(cfg_no_url, self.db, self.shop)
        try:
            with patch('aurora_bot.handlers_admin_stars.screen', new_callable=AsyncMock) as st_scr:
                await stars_add_start(self._call('adm:stars:add'), state, mgr_no_url)
                self.assertIn('HTTPS PUBLIC_BASE_URL', st_scr.await_args.args[1])
                self.assertIn('не задан', st_scr.await_args.args[1])
        finally:
            await mgr_no_url.close()

        # Failing /health shows Nginx/Caddy proxy hint.
        with patch.object(self.receivers, 'probe_public_health', new=AsyncMock(return_value=(False, 'HTTP 502'))), \
             patch('aurora_bot.handlers_admin_stars.screen', new_callable=AsyncMock) as st_scr:
            await stars_add_start(self._call('adm:stars:add'), state, self.receivers)
            state.set_state.assert_not_awaited()
            self.assertIn('HTTP 502', st_scr.await_args.args[1])
            self.assertIn('Nginx/Caddy', st_scr.await_args.kwargs['rich_html'])

        # All checks passing enters FSM add_token with batch/forwarded paste instructions.
        with patch.object(self.receivers, 'probe_public_health', new=AsyncMock(return_value=(True, '200 OK'))), \
             patch('aurora_bot.handlers_admin_stars.screen', new_callable=AsyncMock) as st_scr:
            await stars_add_start(self._call('adm:stars:add'), state, self.receivers)
            state.set_state.assert_awaited_once()
            self.assertIn('1 токен или сразу несколько', st_scr.await_args.args[1])
            self.assertIn('@BotFather', st_scr.await_args.args[1])
            self.assertIn('200 OK', st_scr.await_args.args[1])

    async def test_batch_add_activate_ready_and_secret_safety(self):
        foreign_id = 300003
        foreign_token = self._extra_token(foreign_id, 'Foreign')
        self.bots_by_token[foreign_token] = _fake_bot(
            foreign_id, 'foreign_bot', webhook_url='https://other.example/hook',
        )
        self.main_bot.delete_message = AsyncMock(return_value=True)
        state = NS(set_state=AsyncMock(), clear=AsyncMock())

        raw = (
            'Forwarded from @BotFather:\n'
            f'{REC1_TOKEN}\n'
            f'{REC2_TOKEN}\n'
            f'{foreign_token}\n'
            f'{MAIN_TOKEN}\n'
            f'{REC1_TOKEN}\n'
            '123:malformed\n'
        )
        with patch('aurora_bot.handlers_admin_stars.screen', new_callable=AsyncMock) as st_scr:
            await stars_add_finish(self._msg(raw), self.main_bot, state, self.db, self.receivers)
            self.main_bot.delete_message.assert_awaited_once_with(99, 777, request_timeout=5)
            state.clear.assert_awaited_once()
            out_text = st_scr.await_args.args[1]
            markup_str = str(st_scr.await_args.kwargs['reply_markup'])
            self.assertIn('✅ @pay_one_bot', out_text)
            self.assertIn('✅ @pay_two_bot', out_text)
            self.assertIn(f'⚠️ ID <code>{foreign_id}</code>', out_text)
            self.assertIn('❌', out_text)
            self.assertIn('adm:stars:actready', markup_str)
            self.assertIn(f'adm:stars:fw:{foreign_id}', markup_str)
            for secret in (REC1_TOKEN, REC2_TOKEN, foreign_token, MAIN_TOKEN):
                self.assertNotIn(secret, out_text)
                self.assertNotIn(secret, markup_str)

        # Both connected receivers stay in reserve until explicit 1-click activation.
        self.assertEqual((await self.receivers.get_receiver(REC1_ID))['status'], 'reserve')
        self.assertEqual((await self.receivers.get_receiver(REC2_ID))['status'], 'reserve')
        self.assertEqual((await self.receivers.routing_settings())['mode'], 'single')
        self.assertFalse((await self.receivers.routing_settings())['allow_main_fallback'])

        # Activate ready reserves -> activates both and auto-switches main -> round_robin.
        with patch('aurora_bot.handlers_admin_stars.screen', new_callable=AsyncMock) as st_scr:
            call = self._call('adm:stars:actready')
            await stars_activate_ready(call, self.db, self.receivers)
            self.assertIn('Активировано касс: 2', call.answer.await_args.args[0])
            self.assertIn('Равномерное распределение', st_scr.await_args.args[1])
        self.assertEqual((await self.receivers.get_receiver(REC1_ID))['status'], 'active')
        self.assertEqual((await self.receivers.get_receiver(REC2_ID))['status'], 'active')
        self.assertEqual((await self.receivers.routing_settings())['mode'], 'round_robin')

        # Toggle RR directly from receiver card.
        with patch('aurora_bot.handlers_admin_stars.screen', new_callable=AsyncMock) as st_scr:
            await stars_toggle_rr_card(self._call(f'adm:stars:rrc:{REC1_ID}'), self.db, self.receivers)
            self.assertEqual((await self.receivers.get_receiver(REC1_ID))['rr_enabled'], 0)
            self.assertIn('🔁 RR: Выкл', str(st_scr.await_args.kwargs['reply_markup']))
            await stars_toggle_rr_card(self._call(f'adm:stars:rrc:{REC1_ID}'), self.db, self.receivers)
            self.assertEqual((await self.receivers.get_receiver(REC1_ID))['rr_enabled'], 1)
            self.assertIn('🔁 RR: Вкл', str(st_scr.await_args.kwargs['reply_markup']))

    async def test_activate_ready_single_switches_to_single_mode(self):
        await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)
        activated, switched = await self.receivers.activate_ready_receivers(actor_id=99)
        self.assertEqual(activated, [REC1_ID])
        self.assertEqual(switched, 'single')
        routing = await self.receivers.routing_settings()
        self.assertEqual(routing['mode'], 'single')
        self.assertEqual(routing['selected_bot_id'], REC1_ID)

    async def test_webhook_rejects_missing_pre_checkout_update_and_diagnostics_rich_errors(self):
        bad_bot = _fake_bot(REC1_ID, 'pay_one_bot', balance=100)

        async def bad_get_webhook_info(**_kw):
            return NS(
                url=bad_bot._state['webhook_url'],
                pending_update_count=0,
                last_error_message='SSL handshake failed',
                allowed_updates=['message'],
            )

        bad_bot.get_webhook_info = AsyncMock(side_effect=bad_get_webhook_info)
        self.bots_by_token[REC1_TOKEN] = bad_bot

        with self.assertRaises(StarsReceiverError) as ctx:
            await self.receivers.connect_receiver(REC1_TOKEN, actor_id=99)
        self.assertIn('allowed_updates', str(ctx.exception))

        # Verify diagnostics flags missing pre_checkout_query, unhealthy /health, and puts errors in rich_html.
        with patch.object(self.receivers, 'probe_public_health', new=AsyncMock(return_value=(False, 'таймаут соединения'))), \
             patch('aurora_bot.handlers_admin_stars.screen', new_callable=AsyncMock) as st_scr:
            await stars_diagnostics(self._call(f'adm:stars:diag:{REC1_ID}'), self.receivers)
            diag = await self.receivers.diagnostics(REC1_ID)
            self.assertFalse(diag['webhook_updates_ok'])
            self.assertFalse(diag['webhook_ok'])
            self.assertFalse(diag['public_health_ok'])
            rich = st_scr.await_args.kwargs['rich_html']
            self.assertIn('SSL handshake failed', rich)
            self.assertIn('таймаут соединения', rich)
            self.assertIn('Updates (pre_checkout)', rich)

    async def test_hub_routing_and_analytics_pagination_with_six_receivers(self):
        for i in range(6):
            bid = 500001 + i
            tok = self._extra_token(bid, f'Pag{i}')
            self.bots_by_token[tok] = _fake_bot(bid, f'pag_{i}_bot', balance=1000 + i)
            await self.receivers.connect_receiver(tok, actor_id=99)

        with patch('aurora_bot.handlers_admin_stars.screen', new_callable=AsyncMock) as st_scr:
            # Hub with 6 ready reserve receivers keeps <= 10 button rows, tx:0:0, and actready.
            await stars_hub(self._call('adm:stars:p:0'), self.db, self.receivers)
            hub_kb = st_scr.await_args.kwargs['reply_markup'].inline_keyboard
            self.assertLessEqual(len(hub_kb), 10)
            hub_cbs = {b.callback_data for r in hub_kb for b in r}
            self.assertIn('adm:stars:tx:0:0', hub_cbs)
            self.assertIn('adm:stars:actready', hub_cbs)

            # Activate all 6 -> switch to round_robin automatically.
            await self.receivers.activate_ready_receivers(actor_id=99)

            # Routing screen paginates 4 + 2 across pages 0 and 1.
            await stars_routing_screen(self._call('adm:stars:mode:0'), self.receivers)
            mode0_kb = st_scr.await_args.kwargs['reply_markup'].inline_keyboard
            self.assertLessEqual(len(mode0_kb), 10)
            self.assertIn('adm:stars:mode:1', str(mode0_kb))
            self.assertIn('@pag_0_bot', str(mode0_kb))
            self.assertNotIn('@pag_5_bot', str(mode0_kb))

            await stars_routing_screen(self._call('adm:stars:mode:1'), self.receivers)
            mode1_kb = st_scr.await_args.kwargs['reply_markup'].inline_keyboard
            self.assertLessEqual(len(mode1_kb), 10)
            self.assertIn('@pag_4_bot', str(mode1_kb))
            self.assertIn('@pag_5_bot', str(mode1_kb))

            # Analytics screen paginates 5 + 1 across pages 0 and 1 and shows CR for main bot.
            await stars_analytics_all(self._call('adm:stars:an:7:0'), self.db, self.receivers)
            an0_text = st_scr.await_args.args[1]
            an0_kb = st_scr.await_args.kwargs['reply_markup'].inline_keyboard
            self.assertLessEqual(len(an0_kb), 10)
            self.assertIn('Основной бот (истор.)', an0_text)
            self.assertIn('CR', an0_text)
            self.assertIn('adm:stars:an:7:1', str(an0_kb))

            await stars_analytics_all(self._call('adm:stars:an:7:1'), self.db, self.receivers)
            an1_text = st_scr.await_args.args[1]
            an1_kb = st_scr.await_args.kwargs['reply_markup'].inline_keyboard
            self.assertLessEqual(len(an1_kb), 10)
            self.assertIn('@pag_5_bot', an1_text)
            self.assertIn('adm:stars:an:7:1', str(an1_kb))


if __name__ == '__main__':
    unittest.main()
