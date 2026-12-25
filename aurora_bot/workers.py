"""Retry payment reconciliation and access jobs independently."""
from __future__ import annotations

import asyncio
import logging
from time import time

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import TransactionPartnerUser

from .alerts import (
    dispatch_abandoned_cart_reminders,
    dispatch_cold_start_nudges,
    dispatch_tariff_view_reminders,
    dispatch_trial_upsell_touchpoints,
    dispatch_whale_alerts,
    fire_ops_alert,
    format_alert_error,
    record_transient_failure,
    resolve_ops_alert,
)
from .pushes import (
    dispatch_promo_expiry_reminders,
    dispatch_promo_pushes,
    dispatch_review_pushes,
    dispatch_winback_pushes,
)
from .config import Config
from .db import Database, in_seconds, now
from .service import Shop, ShopError
from .access import AccessManager, is_transient_telegram_error
from .payments import CryptoPay, GatewayError, GatewayUnavailable, Payments, invoice_identifier
from .ui import esc
from .micro_offers import dispatch_micro_offers
from .storefront import selected_layout, storefront_scope

logger = logging.getLogger(__name__)


async def reconcile_star_page(bot: Bot, shop: Shop, offset: int, limit: int = 100, *,
                              payment_bot_id: int = 0, db: Database | None = None) -> int:
    ledger = await bot.get_star_transactions(offset=offset, limit=limit, request_timeout=15)
    bot_id = int(payment_bot_id)
    if db is not None:
        from .stars_analytics import record_star_transactions
        try:
            await record_star_transactions(db, bot_id, ledger.transactions)
        except Exception:
            logger.debug('Could not log Stars transactions for bot %s', bot_id, exc_info=True)
    # Close refunds before settling receipts from the same batch, so an
    # already-refunded order cannot reach the access worker in between.
    for entry in ledger.transactions:
        receiver = getattr(entry, 'receiver', None)
        if (not getattr(entry, 'nanostar_amount', 0) and entry.amount
                and isinstance(receiver, TransactionPartnerUser)
                and receiver.transaction_type == 'invoice_payment'):
            if bot_id == 0:
                await shop.refund_stars(entry.id, abs(entry.amount), user_id=receiver.user.id,
                                        order_id=receiver.invoice_payload)
            else:
                await shop.refund_stars(entry.id, abs(entry.amount), user_id=receiver.user.id,
                                        order_id=receiver.invoice_payload, payment_bot_id=bot_id)
    for entry in reversed(ledger.transactions):
        if getattr(entry, 'nanostar_amount', 0):
            continue
        source = getattr(entry, 'source', None)
        if (entry.amount > 0 and isinstance(source, TransactionPartnerUser)
                and source.transaction_type == 'invoice_payment' and source.invoice_payload):
            try:
                if bot_id == 0:
                    await shop.settle_stars(source.invoice_payload, source.user.id, entry.amount, entry.id,
                                            paid_at=entry.date)
                else:
                    await shop.settle_stars(source.invoice_payload, source.user.id, entry.amount, entry.id,
                                            paid_at=entry.date, payment_bot_id=bot_id)
            except ShopError as exc:
                logger.warning('Unmatched Stars invoice %r (bot=%s): %s', source.invoice_payload, bot_id, exc)
    return len(ledger.transactions)


async def _probe_star_entry_id(bot: Bot, offset: int) -> tuple[bool, str | None]:
    """Fetch a single entry at offset to test whether the chronological ledger extends that far."""
    ledger = await bot.get_star_transactions(offset=offset, limit=1, request_timeout=15)
    txs = getattr(ledger, 'transactions', None) or []
    if not txs:
        return False, None
    return True, getattr(txs[0], 'id', None)


async def _find_star_ledger_end(bot: Bot, known_offset: int, limit: int) -> int | None:
    """Locate total transaction count in Telegram's oldest-first ledger via bounded binary search."""
    has_next, next_id = await _probe_star_entry_id(bot, known_offset + limit)
    if not has_next:
        return known_offset + limit
    _, ref_id = await _probe_star_entry_id(bot, known_offset)
    if next_id is not None and next_id == ref_id:
        # Mock ignores offset and returns a fixed page.
        return None
    prev_id = next_id
    lo = known_offset + limit + 1
    probe_step = limit
    hi = lo + probe_step
    max_probe = lo + 1_000_000
    while hi <= max_probe:
        exists, entry_id = await _probe_star_entry_id(bot, hi)
        if not exists:
            break
        if entry_id is not None and entry_id == prev_id:
            return None
        prev_id = entry_id
        lo = hi + 1
        probe_step *= 2
        hi = lo + probe_step
    else:
        return None
    while lo < hi:
        mid = (lo + hi) // 2
        exists, _ = await _probe_star_entry_id(bot, mid)
        if exists:
            lo = mid + 1
        else:
            hi = mid
    return lo


async def reconcile_stars(bot: Bot, db: Database, shop: Shop, stars_receivers=None, config: Config | None = None):
    """Reconcile main bot and connected Stars receivers independently with per-bot cursors."""
    from .stars_analytics import (
        _sync_lock,
        clear_stars_sync_retry_after,
        record_sync_failure,
        record_sync_success,
        set_stars_sync_retry_after,
        stars_sync_retry_remaining,
        sync_bot_ledger,
        sync_star_balance,
    )

    limit = 100
    overlap = 20
    step = limit - overlap
    main_lock = _sync_lock(db, 0)
    if not main_lock.locked() and stars_sync_retry_remaining(db, 0) <= 0:
        try:
            async with main_lock:
                cursor = await db.setting('stars_ledger_offset')
                try:
                    saved_offset = max(0, int((cursor or {}).get('value') or 0))
                except (TypeError, ValueError):
                    saved_offset = 0

                existing_main_state = await db.read('SELECT history_complete FROM stars_sync_state WHERE bot_id=0')
                started_complete = saved_offset == 0 or bool((existing_main_state or {}).get('history_complete'))
                offset = saved_offset
                count = await reconcile_star_page(bot, shop, offset, limit, payment_bot_id=0, db=db)
                if offset > 0 and count == 0:
                    offset = max(0, offset - step)
                    count = await reconcile_star_page(bot, shop, offset, limit, payment_bot_id=0, db=db)
                    if count == 0 and offset > 0:
                        offset = 0
                        started_complete = True
                        count = await reconcile_star_page(bot, shop, 0, limit, payment_bot_id=0, db=db)

                steps = 0
                while count == limit and steps < 2:
                    steps += 1
                    offset += step
                    count = await reconcile_star_page(bot, shop, offset, limit, payment_bot_id=0, db=db)

                reached_end = count < limit
                # Read the newest tail page separately when there is a backlog so new payments
                # settle right away while the cursor only advances over contiguously processed pages.
                if not reached_end:
                    total = await _find_star_ledger_end(bot, offset, limit)
                    if total is not None:
                        tail_offset = max(0, total - (limit - 10))
                        if tail_offset > offset:
                            await reconcile_star_page(bot, shop, tail_offset, limit, payment_bot_id=0, db=db)

                if offset == 0 and count < step:
                    next_offset = 0
                else:
                    next_offset = offset + max(0, count - overlap)
                if next_offset != saved_offset:
                    await db.set_setting('stars_ledger_offset', str(next_offset))
                bal_stars, bal_nanos, bal_warn = await sync_star_balance(bot, db, 0)
                await record_sync_success(
                    db, 0, ledger_offset=next_offset, history_complete=started_complete and reached_end,
                    balance_stars=bal_stars, balance_nanos=bal_nanos, balance_warning=bal_warn,
                )
            clear_stars_sync_retry_after(db, 0)
            await resolve_ops_alert(db, 'reconcile:stars:0')
        except Exception as exc:
            if isinstance(exc, TelegramRetryAfter):
                set_stars_sync_retry_after(db, 0, exc.retry_after)
            await record_sync_failure(db, 0, f'{type(exc).__name__}: {exc}')
            transient = is_transient_telegram_error(exc)
            if not transient or record_transient_failure(db, 'reconcile:stars:0') >= 3:
                err_detail = (
                    esc(format_alert_error(exc))
                    if isinstance(exc, TelegramRetryAfter)
                    else f'<code>{esc(type(exc).__name__)}</code>: {esc(format_alert_error(exc))}'
                )
                await fire_ops_alert(
                    bot, db, config, 'reconcile:stars:0',
                    f'⚠️ <b>Падает сверка Stars (основной бот)</b>\n'
                    f'Ошибка: {err_detail}',
                )
            if stars_receivers is None:
                raise
            logger.warning('Main bot Stars reconciliation failed, continuing with receivers: %s', type(exc).__name__)

    if stars_receivers is not None:
        receivers = await stars_receivers.list_receivers(include_archived=True)
        sem = asyncio.Semaphore(3)

        async def sync_receiver(rec: dict):
            bid = int(rec['bot_id'])
            if not rec['configured'] or stars_sync_retry_remaining(db, bid) > 0:
                return
            if rec['status'] == 'archived':
                has_open = await db.read(
                    "SELECT 1 FROM orders WHERE provider='stars' AND payment_bot_id=? AND status IN ('pending','expired','paid') LIMIT 1",
                    (bid,),
                )
                if not has_open:
                    return
            alert_key = f'reconcile:stars:{bid}'
            async with sem:
                try:
                    rec_bot = await stars_receivers.get_bot(bid)
                except Exception as exc:
                    await record_sync_failure(db, bid, f'{type(exc).__name__}: {exc}')
                    transient = is_transient_telegram_error(exc)
                    if not transient or record_transient_failure(db, alert_key) >= 3:
                        await fire_ops_alert(
                            bot, db, config, alert_key,
                            f'⚠️ <b>Падает сверка кассы Stars</b>\n'
                            f'Касса: <code>{bid}</code>\n'
                            f'Ошибка: <code>{esc(type(exc).__name__)}</code>: {esc(format_alert_error(exc))}',
                        )
                    return
                result = await sync_bot_ledger(rec_bot, db, shop, bot_id=bid)
                if isinstance(result, dict) and result.get('ok'):
                    await resolve_ops_alert(db, alert_key)
                elif isinstance(result, dict) and not result.get('skipped'):
                    if not result.get('transient') or record_transient_failure(db, alert_key) >= 3:
                        await fire_ops_alert(
                            bot, db, config, alert_key,
                            f'⚠️ <b>Падает сверка кассы Stars</b>\n'
                            f'Касса: <code>{bid}</code>\n'
                            f'Ошибка: {esc(format_alert_error(result.get("error") or result.get("reason") or "unknown"))}',
                        )

        await asyncio.gather(*(sync_receiver(rec) for rec in receivers), return_exceptions=True)


async def recover_crypto_invoices(db: Database, payments: Payments, crypto: CryptoPay):
    missing = """provider='cryptopay' AND external_id='' AND refund_requested_at IS NULL
        AND status IN ('pending','expired')"""
    recent_cutoff = in_seconds(-3 * 86400)
    current_ts = now()
    if not await db.read(
        f"""SELECT 1 FROM orders
            WHERE {missing}
              AND (created_at>=? OR ((payment_url!='' OR invoice_sending_at IS NOT NULL)
                                     AND (reconcile_at IS NULL OR reconcile_at<=?)))
            LIMIT 1""",
        (recent_cutoff, current_ts),
    ):
        return

    async def process_page(items: list, expected_status: str) -> None:
        for invoice in items:
            if not isinstance(invoice, dict) or not isinstance(invoice.get('payload'), str):
                continue
            order = await db.read(f'SELECT * FROM orders WHERE id=? AND {missing}', (invoice['payload'],))
            if not order or invoice.get('status') != expected_status or not crypto.matches(order, invoice):
                continue
            try:
                await payments.sync_crypto_invoice(order, invoice, invoice_identifier(invoice.get('invoice_id')))
            except (GatewayError, ShopError):
                logger.warning('Could not bind Crypto Pay invoice to order %s', order['id'], exc_info=True)

    cursor = await db.setting('crypto_paid_invoice_offset')
    try:
        offset = max(0, int(cursor['value'])) if cursor else 0
    except (TypeError, ValueError):
        offset = 0
    scan_flag = await db.setting('crypto_paid_scan_from_zero')
    from_zero = offset == 0 or (scan_flag is not None and scan_flag['value'] == '1')
    limit = 100
    invoices = await crypto.invoices({'status': 'paid', 'offset': offset, 'count': limit})
    await process_page(invoices, 'paid')

    if len(invoices) == limit:
        await db.set_setting('crypto_paid_invoice_offset', str(offset + limit))
        await db.set_setting('crypto_paid_scan_from_zero', '1' if from_zero else '0')
    else:
        await db.set_setting('crypto_paid_invoice_offset', '0')
        await db.set_setting('crypto_paid_scan_from_zero', '0')
        if from_zero:
            await db.execute(
                f"""UPDATE orders SET reconcile_at=?
                    WHERE {missing} AND created_at<?
                      AND (payment_url!='' OR invoice_sending_at IS NOT NULL)
                      AND (reconcile_at IS NULL OR reconcile_at<=?)""",
                (in_seconds(86400), recent_cutoff, current_ts),
            )


async def reconcile_external(config: Config, db: Database, payments: Payments, bot: Bot | None = None):
    # Disabling checkout must not interrupt reconciliation of already issued invoices.
    crypto = payments.crypto if payments.crypto.token else None
    banks = tuple(payments.bank_adapters) or (None,)
    bank_slots = ','.join('?' for _ in banks)
    enabled = [name for name, active in (('cryptopay', crypto is not None), ('2328', config.gateway_configured))
               if active]
    enabled.extend(payments.bank_adapters)
    if not enabled:
        return
    placeholders = ','.join('?' for _ in enabled)
    recent = in_seconds(-3 * 86400)
    rows = await db.read(f"""SELECT * FROM orders WHERE provider IN ({placeholders})
        AND status IN ('pending','expired')
        AND (created_at>? OR (provider='2328' AND refund_requested_at IS NOT NULL))
        AND NOT (provider='cryptopay' AND refund_requested_at IS NOT NULL)
        AND (external_id!='' OR provider='2328' OR (provider IN ({bank_slots}) AND invoice_sending_at IS NOT NULL))
        AND (reconcile_at IS NULL OR reconcile_at<=?)
        ORDER BY COALESCE(reconcile_at, created_at), id LIMIT 10""",
        (*enabled, recent, *banks, now()), many=True)
    # A payment made before a long outage must still be recoverable. Keep a
    # separate, small archive batch so unpaid old invoices cannot starve new ones.
    rows += await db.read(f"""SELECT * FROM orders WHERE provider IN ({placeholders})
        AND status IN ('pending','expired') AND created_at<=? AND refund_requested_at IS NULL
        AND (external_id!='' OR (provider='2328' AND (payment_url!='' OR invoice_sending_at IS NOT NULL))
             OR (provider IN ({bank_slots}) AND invoice_sending_at IS NOT NULL))
        AND (reconcile_at IS NULL OR reconcile_at<=?)
        ORDER BY COALESCE(reconcile_at,created_at),id LIMIT 2""", (*enabled, recent, *banks, now()), many=True)
    refund_providers = ['2328'] if config.gateway_configured else []
    refund_providers.extend(name for name, adapter in payments.bank_adapters.items()
                            if getattr(adapter, 'supports_refunds', True))
    if refund_providers:
        refund_slots = ','.join('?' for _ in refund_providers)
        rows += await db.read(f"""SELECT * FROM orders WHERE provider IN ({refund_slots}) AND status='paid' AND external_id!=''
            AND (reconcile_at IS NULL OR reconcile_at<=?)
            ORDER BY refund_requested_at IS NULL, COALESCE(reconcile_at,paid_at),id LIMIT 5""",
            (*refund_providers, now()), many=True)

    sem = asyncio.Semaphore(3)
    succeeded_providers: set[str] = set()
    failed_providers: set[str] = set()
    hard_alerted_providers: set[str] = set()
    transient_failures: dict[str, tuple[dict, Exception]] = {}

    async def check(order):
        paid = order['status'] == 'paid'
        awaiting_refund = bool(order['refund_requested_at'])
        provider = str(order['provider'])
        alert_key = f'reconcile:{provider}'
        retry_after_wait: int | None = None
        async with sem:
            try:
                await payments.reconcile(order, refund_only=paid or awaiting_refund,
                                         crypto=crypto if provider == 'cryptopay' else None)
                if order.get('external_id') and not (provider == 'cryptopay' and (paid or awaiting_refund)):
                    succeeded_providers.add(provider)
            except Exception as exc:
                failed_providers.add(provider)
                logger.warning('External reconciliation failed for order %s', order['id'], exc_info=True)
                if isinstance(exc, GatewayUnavailable) and exc.retry_after:
                    retry_after_wait = exc.retry_after
                if order.get('external_id') and bot is not None:
                    transient = isinstance(exc, (GatewayUnavailable, aiohttp.ClientError, TimeoutError))
                    if transient:
                        transient_failures.setdefault(provider, (order, exc))
                    else:
                        hard_alerted_providers.add(provider)
                        await fire_ops_alert(
                            bot, db, config, alert_key,
                            f"⚠️ <b>Падает сверка платежей ({esc(provider)})</b>\n"
                            f"Заказ: <code>{esc(order['id'][:8])}</code>\n"
                            f"Ошибка: <code>{esc(type(exc).__name__)}</code>: {esc(format_alert_error(exc))}",
                        )
            finally:
                current = await db.read('SELECT * FROM orders WHERE id=?', (order['id'],))
                if not current or current['status'] == 'failed' or (
                    current['provider'] == 'cryptopay' and current['refund_requested_at']
                ):
                    await db.execute('UPDATE orders SET reconcile_at=NULL WHERE id=?', (order['id'],))
                else:
                    expired_long = current['status'] == 'expired' and current['expires_at'] <= in_seconds(-2 * 3600)
                    wait = (60 if current['refund_requested_at'] else 3600 if current['status'] == 'paid'
                            else 86400 if current['created_at'] <= recent
                            else 1800 if expired_long
                            else 300 if current['expires_at'] <= now() else config.poll_seconds)
                    if retry_after_wait:
                        wait = max(wait, min(retry_after_wait, 3600))
                    await db.execute("""UPDATE orders SET reconcile_at=? WHERE id=? AND status=?
                        AND refund_requested_at IS ? AND reconcile_at IS ?""",
                        (in_seconds(wait), order['id'], current['status'],
                         current['refund_requested_at'], current['reconcile_at']))

    async def safe_recover():
        try:
            await recover_crypto_invoices(db, payments, crypto)
        except Exception:
            logger.warning('Crypto Pay batch recovery failed', exc_info=True)

    checks = [check(order) for order in rows]
    if crypto:
        checks.append(safe_recover())
    await asyncio.gather(*checks)
    for provider, (sample_order, sample_exc) in transient_failures.items():
        if provider in hard_alerted_providers:
            continue
        alert_key = f'reconcile:{provider}'
        if record_transient_failure(db, alert_key) >= 3:
            await fire_ops_alert(
                bot, db, config, alert_key,
                f"⚠️ <b>Падает сверка платежей ({esc(provider)})</b>\n"
                f"Заказ: <code>{esc(sample_order['id'][:8])}</code>\n"
                f"Ошибка: <code>{esc(type(sample_exc).__name__)}</code>: {esc(format_alert_error(sample_exc))}",
            )
    for provider in succeeded_providers - failed_providers:
        await resolve_ops_alert(db, f'reconcile:{provider}')


async def maintain_access(bot: Bot, db: Database, access: AccessManager, config: Config | None = None):
    await db.execute("UPDATE orders SET status='expired' WHERE status='pending' AND expires_at<=?", (now(),))
    await db.execute('DELETE FROM welcome_requests WHERE requested_at<?', (int(time()) - 86400,))
    await access.revoke_expired(bot)
    await access.provision(bot)
    await dispatch_whale_alerts(bot, db, config)


async def notify_purchase_expiry(bot: Bot, access: AccessManager):
    await access.notify_expiry(bot, before=True)
    await access.notify_expiry(bot, before=False)


async def dispatch_marketing(bot: Bot, db: Database, shop: Shop, payments: Payments | None = None,
                             config: Config | None = None):
    for dispatch in (
        dispatch_abandoned_cart_reminders,
        dispatch_promo_expiry_reminders,
        dispatch_trial_upsell_touchpoints,
        dispatch_tariff_view_reminders,
        dispatch_cold_start_nudges,
        dispatch_promo_pushes,
        dispatch_winback_pushes,
        dispatch_micro_offers,
        dispatch_review_pushes,
    ):
        try:
            with storefront_scope(await selected_layout(db)):
                if dispatch is dispatch_trial_upsell_touchpoints:
                    await dispatch(bot, db, shop, include_pre_expiry=False)
                elif dispatch is dispatch_micro_offers:
                    await dispatch(bot, db, payments=payments, config=config)
                else:
                    await dispatch(bot, db, shop)
        except Exception:
            logger.exception('%s failed, will retry', dispatch.__name__)


async def run_periodically(name, interval, operation, *args):
    while True:
        try:
            await operation(*args)
        except Exception:
            logger.exception('%s failed, will retry', name)
        await asyncio.sleep(interval)
