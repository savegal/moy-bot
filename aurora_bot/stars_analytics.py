"""Stars ledger ingestion, hold estimation, receiver KPIs, and cohort unit economics."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import logging
from time import monotonic

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import TransactionPartnerUser

from .analytics import net_revenue_sql, report_cutoff, revenue_rates
from .db import Database, commercial_order_sql, non_test_user_sql, now
from .stars_security import redact_secrets

log = logging.getLogger(__name__)

STARS_HOLD_DAYS = 21
NANOS_PER_STAR = 1_000_000_000
_SYNC_LOCKS: dict[tuple[str, int], asyncio.Lock] = {}


def _sync_lock(db: Database, bot_id: int) -> asyncio.Lock:
    key = (db.path, bot_id)
    lock = _SYNC_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _SYNC_LOCKS[key] = lock
    return lock


def _retry_after_map(db: Database) -> dict[int, float]:
    mapping = getattr(db, '_stars_sync_retry_after', None)
    if mapping is None:
        mapping = {}
        setattr(db, '_stars_sync_retry_after', mapping)
    return mapping


def stars_sync_retry_remaining(db: Database, bot_id: int) -> float:
    """Return remaining flood-control backoff seconds for a bot's Stars ledger sync."""
    until = _retry_after_map(db).get(int(bot_id), 0.0)
    return max(0.0, until - monotonic())


def set_stars_sync_retry_after(db: Database, bot_id: int, seconds: int) -> None:
    """Record Telegram RetryAfter backoff for a bot's Stars ledger sync."""
    backoff = min(300, max(1, int(seconds or 1))) + 1
    _retry_after_map(db)[int(bot_id)] = monotonic() + backoff


def clear_stars_sync_retry_after(db: Database, bot_id: int) -> None:
    """Clear flood-control backoff after a successful Stars ledger sync."""
    mapping = getattr(db, '_stars_sync_retry_after', None)
    if isinstance(mapping, dict):
        mapping.pop(int(bot_id), None)


def _utc_iso(value: object) -> str:
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec='seconds')
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat(timespec='seconds')
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith(('Z', 'z')):
            raw = raw[:-1] + '+00:00'
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat(timespec='seconds')
        except ValueError:
            pass
    return now()


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _total_nanos(amount: int, nanostar_amount: int = 0) -> int:
    return int(amount or 0) * NANOS_PER_STAR + int(nanostar_amount or 0)


def format_star_nanos(total_nanos: int) -> str:
    """Format an exact nanostar sum without floating-point rounding bugs."""
    sign = '−' if total_nanos < 0 else ''
    magnitude = abs(int(total_nanos))
    whole, frac = divmod(magnitude, NANOS_PER_STAR)
    whole_str = f'{whole:,}'.replace(',', ' ')
    if not frac:
        return f'{sign}{whole_str}'
    frac_str = f'{frac:09d}'.rstrip('0')
    return f'{sign}{whole_str}.{frac_str}'


def classify_star_transaction(entry: object) -> dict | None:
    """Extract normalized, secret-free ledger row fields from a Telegram StarTransaction."""
    tx_id = str(getattr(entry, 'id', '') or '').strip()
    if not tx_id:
        return None
    amount = int(getattr(entry, 'amount', 0) or 0)
    nanos = int(getattr(entry, 'nanostar_amount', 0) or 0)
    source = getattr(entry, 'source', None)
    receiver = getattr(entry, 'receiver', None)
    if source is not None:
        direction = 'in'
        partner = source
    elif receiver is not None:
        direction = 'out'
        partner = receiver
    else:
        direction = 'in' if _total_nanos(amount, nanos) >= 0 else 'out'
        partner = None

    partner_type = str(getattr(partner, 'type', '') or '') if partner is not None else ''
    tx_type = str(getattr(partner, 'transaction_type', '') or '') if partner is not None else ''
    if not tx_type:
        tx_type = partner_type or ('credit' if direction == 'in' else 'debit')

    user_obj = getattr(partner, 'user', None) if partner is not None else None
    user_id = getattr(user_obj, 'id', None)
    if user_id is not None and (isinstance(user_id, bool) or not isinstance(user_id, int)):
        user_id = None

    order_id = ''
    if isinstance(partner, TransactionPartnerUser) or partner_type == 'user':
        raw_payload = getattr(partner, 'invoice_payload', None)
        if isinstance(raw_payload, str) and len(raw_payload) <= 64:
            order_id = raw_payload

    summary_parts = []
    if partner_type:
        summary_parts.append(f'partner={partner_type}')
    if tx_type:
        summary_parts.append(f'type={tx_type}')
    if getattr(partner, 'affiliate', None) is not None:
        summary_parts.append('affiliate=1')
    if getattr(partner, 'subscription_period', None):
        summary_parts.append('subscription=1')

    return {
        'tx_id': tx_id,
        'direction': direction,
        'tx_type': tx_type[:48],
        'partner_type': partner_type[:48],
        'amount': amount,
        'nanostar_amount': nanos,
        'tx_date': _utc_iso(getattr(entry, 'date', None)),
        'user_id': user_id,
        'order_id': order_id,
        'raw_summary': ';'.join(summary_parts)[:200],
    }


async def record_star_transactions(db: Database, bot_id: int, transactions: list | tuple) -> int:
    """Persist StarTransaction items idempotently, keeping reversals distinct by direction & type."""
    stamp = now()
    rows = []
    for entry in transactions:
        parsed = classify_star_transaction(entry)
        if parsed is None:
            continue
        rows.append((
            bot_id,
            parsed['tx_id'],
            parsed['direction'],
            parsed['tx_type'],
            parsed['partner_type'],
            parsed['amount'],
            parsed['nanostar_amount'],
            parsed['tx_date'],
            parsed['user_id'],
            parsed['order_id'],
            parsed['raw_summary'],
            stamp,
        ))
    if not rows:
        return 0

    def save(con):
        con.executemany(
            """INSERT INTO stars_transaction_log(
                   bot_id, tx_id, direction, tx_type, partner_type,
                   amount, nanostar_amount, tx_date, user_id, order_id, raw_summary, synced_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(bot_id, tx_id, direction, tx_type) DO UPDATE SET
                   partner_type=excluded.partner_type,
                   amount=excluded.amount,
                   nanostar_amount=excluded.nanostar_amount,
                   tx_date=excluded.tx_date,
                   user_id=COALESCE(excluded.user_id, stars_transaction_log.user_id),
                   order_id=COALESCE(NULLIF(excluded.order_id, ''), stars_transaction_log.order_id),
                   raw_summary=excluded.raw_summary,
                   synced_at=excluded.synced_at""",
            rows,
        )
        return len(rows)

    return await db.atomic(save)


async def record_sync_failure(db: Database, bot_id: int, error: object, *extra_secrets: str) -> None:
    """Record a sync error without wiping the last successful balance or sync timestamp."""
    safe_error = redact_secrets(error, *extra_secrets)[:300]
    stamp = now()

    def txn(con):
        con.execute(
            """INSERT INTO stars_sync_state(bot_id, last_error, last_error_at)
               VALUES(?,?,?)
               ON CONFLICT(bot_id) DO UPDATE SET
                   last_error=excluded.last_error,
                   last_error_at=excluded.last_error_at""",
            (bot_id, safe_error, stamp),
        )
        if bot_id > 0:
            con.execute(
                'UPDATE stars_receivers SET last_error=? WHERE bot_id=?',
                (safe_error, bot_id),
            )

    await db.atomic(txn)


async def record_sync_success(
    db: Database,
    bot_id: int,
    *,
    ledger_offset: int,
    history_complete: bool,
    balance_stars: int | None = None,
    balance_nanos: int | None = None,
    balance_warning: str = '',
    response_ms: int | None = None,
    update_main_offset: bool = False,
) -> None:
    """Persist cursor, authoritative balance (when fetched), and sync health metadata."""
    stamp = now()
    safe_warn = redact_secrets(balance_warning)[:300]

    def txn(con):
        existing = con.execute(
            'SELECT balance_stars, balance_nanos FROM stars_sync_state WHERE bot_id=?',
            (bot_id,),
        ).fetchone()
        new_stars = balance_stars if balance_stars is not None else (existing['balance_stars'] if existing else None)
        new_nanos = balance_nanos if balance_nanos is not None else (existing['balance_nanos'] if existing else 0)
        con.execute(
            """INSERT INTO stars_sync_state(
                   bot_id, ledger_offset, history_complete, scan_from_start, balance_stars, balance_nanos,
                   last_sync_at, last_error, last_error_at, last_response_ms
               ) VALUES(?,?,?,1,?,?,?,?,?,?)
               ON CONFLICT(bot_id) DO UPDATE SET
                   ledger_offset=excluded.ledger_offset,
                   history_complete=excluded.history_complete,
                   scan_from_start=1,
                   balance_stars=excluded.balance_stars,
                   balance_nanos=excluded.balance_nanos,
                   last_sync_at=excluded.last_sync_at,
                   last_error=excluded.last_error,
                   last_error_at=CASE WHEN excluded.last_error='' THEN NULL ELSE ? END,
                   last_response_ms=COALESCE(excluded.last_response_ms, stars_sync_state.last_response_ms)""",
            (
                bot_id, max(0, int(ledger_offset)), int(history_complete), new_stars, int(new_nanos or 0),
                stamp, safe_warn, stamp if safe_warn else None, response_ms,
                stamp if safe_warn else None,
            ),
        )
        if bot_id > 0:
            con.execute(
                """UPDATE stars_receivers
                   SET balance_stars=?, balance_nanos=?, last_sync_at=?, last_error=?
                   WHERE bot_id=?""",
                (new_stars, int(new_nanos or 0), stamp, safe_warn, bot_id),
            )
        if bot_id == 0 and update_main_offset:
            con.execute(
                "INSERT INTO settings(key,value) VALUES('stars_ledger_offset',?) "
                'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (str(max(0, int(ledger_offset))),),
            )

    await db.atomic(txn)


async def sync_star_balance(bot: Bot, db: Database, bot_id: int, *, timeout: float = 10) -> tuple[int | None, int | None, str]:
    """Fetch getMyStarBalance if supported; return (amount, nanos, warning)."""
    method = getattr(bot, 'get_my_star_balance', None)
    if method is None:
        return None, None, ''
    try:
        bal = await method(request_timeout=timeout)
    except (TelegramAPIError, OSError, TimeoutError) as exc:
        return None, None, f'Баланс временно недоступен: {type(exc).__name__}'
    amount = getattr(bal, 'amount', None)
    if amount is None or isinstance(amount, bool):
        return None, None, 'Некорректный ответ getMyStarBalance'
    nanos = int(getattr(bal, 'nanostar_amount', 0) or 0)
    return int(amount), nanos, ''


async def sync_bot_ledger(
    bot: Bot,
    db: Database,
    shop,
    *,
    bot_id: int = 0,
    full_rescan: bool = False,
    raise_on_error: bool = False,
    max_pages: int = 3,
    limit: int = 100,
    overlap: int = 20,
    extra_secrets: tuple[str, ...] = (),
) -> dict:
    """Synchronize balance and transaction pages for one bot with per-bot lock & cursor."""
    from .workers import _find_star_ledger_end, reconcile_star_page

    lock = _sync_lock(db, bot_id)
    if lock.locked():
        return {'ok': False, 'skipped': True, 'reason': 'already_syncing', 'bot_id': bot_id}

    async with lock:
        started = monotonic()
        if not 0 <= overlap < limit or max_pages < 1:
            raise ValueError('Stars sync requires 0 <= overlap < limit and at least one page')
        step = limit - overlap
        state = await db.read(
            'SELECT ledger_offset, history_complete, scan_from_start FROM stars_sync_state WHERE bot_id=?',
            (bot_id,),
        ) or {}
        raw_cursor = state.get('ledger_offset') or 0
        if bot_id == 0:
            cursor_row = await db.setting('stars_ledger_offset')
            raw_cursor = (cursor_row or {}).get('value') or 0
        try:
            saved_offset = max(0, int(raw_cursor))
        except (TypeError, ValueError):
            saved_offset = 0

        # Only continue a contiguous scan. Old incomplete cursors have no
        # evidence of starting at zero and are rebuilt once after upgrading.
        known_prefix = (state.get('scan_from_start') or state.get('history_complete')) and (
            state.get('ledger_offset') == saved_offset)
        try:
            offset = saved_offset if known_prefix and not full_rescan else 0
            count = await reconcile_star_page(bot, shop, offset, limit, payment_bot_id=bot_id, db=db)
            pages_read = 1
            if offset > 0 and count == 0:
                offset = max(0, offset - step)
                count = await reconcile_star_page(bot, shop, offset, limit, payment_bot_id=bot_id, db=db)
                pages_read += 1
                if count == 0 and offset > 0:
                    offset = 0
                    count = await reconcile_star_page(bot, shop, 0, limit, payment_bot_id=bot_id, db=db)
                    pages_read += 1

            steps = 0
            while count == limit and steps < max_pages - 1:
                steps += 1
                offset += step
                count = await reconcile_star_page(bot, shop, offset, limit, payment_bot_id=bot_id, db=db)
                pages_read += 1

            reached_end = count < limit
            if not reached_end:
                total = await _find_star_ledger_end(bot, offset, limit)
                if total is not None:
                    tail_offset = max(0, total - (limit - min(10, limit // 10)))
                    if tail_offset > offset:
                        await reconcile_star_page(bot, shop, tail_offset, limit, payment_bot_id=bot_id, db=db)
                        pages_read += 1

            next_offset = 0 if (offset == 0 and count < step) else offset + max(0, count - overlap)
            history_complete = reached_end
            bal_stars, bal_nanos, bal_warn = await sync_star_balance(bot, db, bot_id)
            response_ms = max(0, int((monotonic() - started) * 1000))
            await record_sync_success(
                db,
                bot_id,
                ledger_offset=next_offset,
                history_complete=history_complete,
                balance_stars=bal_stars,
                balance_nanos=bal_nanos,
                balance_warning=bal_warn,
                response_ms=response_ms,
                update_main_offset=(bot_id == 0 and (next_offset != saved_offset or full_rescan)),
            )
            clear_stars_sync_retry_after(db, bot_id)
            return {
                'ok': True,
                'bot_id': bot_id,
                'pages': pages_read,
                'next_offset': next_offset,
                'history_complete': history_complete,
                'balance_stars': bal_stars,
                'balance_nanos': bal_nanos,
                'warning': bal_warn,
                'response_ms': response_ms,
            }
        except Exception as exc:
            if raise_on_error:
                raise
            from .access import is_transient_telegram_error
            from .alerts import format_alert_error

            transient = is_transient_telegram_error(exc)
            retry_after = max(1, int(getattr(exc, 'retry_after', 0) or 1)) if isinstance(exc, TelegramRetryAfter) else None
            if retry_after is not None:
                set_stars_sync_retry_after(db, bot_id, retry_after)
            msg = redact_secrets(f'{type(exc).__name__}: {exc}', *extra_secrets)
            clean_err = (
                format_alert_error(exc)
                if isinstance(exc, TelegramRetryAfter)
                else redact_secrets(f'{type(exc).__name__}: {format_alert_error(exc)}', *extra_secrets)
            )
            log.warning('Stars sync failed for bot %s: %s', bot_id, clean_err)
            await record_sync_failure(db, bot_id, msg, *extra_secrets)
            return {
                'ok': False,
                'bot_id': bot_id,
                'error': clean_err,
                'transient': transient,
                'retry_after': retry_after,
            }


async def hold_estimate(db: Database, bot_id: int, *, now_dt: datetime | None = None) -> dict:
    """Estimate available vs 21-day held Stars using exact nanostar math and real balance."""
    current = now_dt or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    state = await db.read('SELECT * FROM stars_sync_state WHERE bot_id=?', (bot_id,))
    bal_stars = state['balance_stars'] if state else None
    bal_nanos = int(state['balance_nanos'] or 0) if state else 0
    last_sync_at = state['last_sync_at'] if state else None
    last_error = (state['last_error'] or '') if state else ''
    history_complete = bool(state['history_complete']) if state else False
    stale = bool(last_error)

    if bal_stars is None:
        return {
            'enough_data': False,
            'total_stars': None,
            'total_nanos': 0,
            'available_est': None,
            'hold_est': None,
            'unlock_schedule': [],
            'reason': 'Недостаточно данных для расчёта (баланс ещё не синхронизирован)',
            'stale': stale,
            'last_sync_at': last_sync_at,
            'last_error': last_error,
        }

    total_nanos = _total_nanos(bal_stars, bal_nanos)
    if total_nanos <= 0:
        return {
            'enough_data': True,
            'total_stars': int(bal_stars),
            'total_nanos': total_nanos,
            'available_est': 0,
            'hold_est': 0,
            'unlock_schedule': [],
            'reason': '',
            'stale': stale,
            'last_sync_at': last_sync_at,
            'last_error': last_error,
        }

    if not history_complete:
        return {
            'enough_data': False,
            'total_stars': int(bal_stars),
            'total_nanos': total_nanos,
            'available_est': None,
            'hold_est': None,
            'unlock_schedule': [],
            'reason': 'Недостаточно данных для расчёта (история транзакций неполная)',
            'stale': stale,
            'last_sync_at': last_sync_at,
            'last_error': last_error,
        }

    txs = await db.read(
        'SELECT tx_id, direction, tx_type, amount, nanostar_amount, tx_date, user_id, order_id '
        'FROM stars_transaction_log WHERE bot_id=? ORDER BY tx_date ASC, tx_id ASC',
        (bot_id,),
        many=True,
    )
    if not txs:
        return {
            'enough_data': False,
            'total_stars': int(bal_stars),
            'total_nanos': total_nanos,
            'available_est': None,
            'hold_est': None,
            'unlock_schedule': [],
            'reason': 'Недостаточно данных для расчёта (журнал транзакций пуст при ненулевом балансе)',
            'stale': stale,
            'last_sync_at': last_sync_at,
            'last_error': last_error,
        }

    # Group outgoing refunds so refunded incoming payments do not inflate the estimated hold.
    refunds_by_order: dict[str, int] = defaultdict(int)
    refunds_by_tx: dict[str, int] = defaultdict(int)
    ledger_net_nanos = 0
    for tx in txs:
        mag = abs(_total_nanos(tx['amount'], tx['nanostar_amount']))
        if tx['direction'] == 'in':
            ledger_net_nanos += mag
        else:
            ledger_net_nanos -= mag
            if tx['tx_type'] == 'invoice_payment':
                if tx['order_id']:
                    refunds_by_order[tx['order_id']] += mag
                else:
                    refunds_by_tx[tx['tx_id']] += mag

    by_unlock_day: dict[str, int] = defaultdict(int)
    raw_hold_nanos = 0
    hold_delta = timedelta(days=STARS_HOLD_DAYS)
    for tx in txs:
        if tx['direction'] != 'in':
            continue
        tx_dt = _parse_utc(tx['tx_date'])
        if tx_dt is None:
            continue
        unlock_dt = tx_dt + hold_delta
        if unlock_dt <= current:
            continue
        tx_nanos = abs(_total_nanos(tx['amount'], tx['nanostar_amount']))
        if tx['order_id'] and refunds_by_order.get(tx['order_id'], 0) > 0:
            deduct = min(tx_nanos, refunds_by_order[tx['order_id']])
            refunds_by_order[tx['order_id']] -= deduct
            tx_nanos -= deduct
        elif refunds_by_tx.get(tx['tx_id'], 0) > 0:
            deduct = min(tx_nanos, refunds_by_tx[tx['tx_id']])
            refunds_by_tx[tx['tx_id']] -= deduct
            tx_nanos -= deduct
        if tx_nanos > 0:
            raw_hold_nanos += tx_nanos
            by_unlock_day[unlock_dt.strftime('%Y-%m-%d')] += tx_nanos

    discrepancy = abs(ledger_net_nanos - total_nanos) > NANOS_PER_STAR
    effective_hold_nanos = min(total_nanos, raw_hold_nanos)
    available_nanos = max(0, total_nanos - effective_hold_nanos)

    # Scale unlock schedule down proportionally if real balance is lower than raw held sum.
    schedule: list[tuple[str, int]] = []
    if raw_hold_nanos > 0 and effective_hold_nanos > 0:
        for iso_day in sorted(by_unlock_day):
            day_nanos = by_unlock_day[iso_day]
            if effective_hold_nanos < raw_hold_nanos:
                day_nanos = (day_nanos * effective_hold_nanos) // raw_hold_nanos
            day_stars = round(day_nanos / NANOS_PER_STAR)
            if day_stars > 0:
                _, month, day = iso_day.split('-')
                schedule.append((f'{day}.{month}', day_stars))

    reason = ''
    if discrepancy:
        reason = 'Расчёт ориентировочный: журнал отличается от текущего баланса'
    return {
        'enough_data': True,
        'total_stars': int(bal_stars),
        'total_nanos': total_nanos,
        'available_est': int(available_nanos // NANOS_PER_STAR),
        'hold_est': int(round(effective_hold_nanos / NANOS_PER_STAR)),
        'unlock_schedule': schedule,
        'reason': reason,
        'discrepancy': discrepancy,
        'stale': stale,
        'last_sync_at': last_sync_at,
        'last_error': last_error,
    }


async def receiver_metrics(db: Database, bot_id: int | None = None, *, days: int | None = None) -> dict:
    """Compute Stars metrics and unified-cohort invoice conversion for one receiver or all."""
    cutoff = report_cutoff(days)
    rates = await revenue_rates(db)
    star_rub = rates['star_usd'] * rates['usd_rub']
    bot_filter = 'AND payment_bot_id=:bot_id' if bot_id is not None else ''
    params = {'cutoff': cutoff, 'bot_id': bot_id}
    paid_row = await db.read(
        f"""SELECT
                COUNT(*) AS paid_orders,
                COUNT(DISTINCT user_id) AS unique_buyers,
                COALESCE(SUM(amount_stars), 0) AS gross_stars
            FROM orders
            WHERE provider='stars' AND is_test=0 AND status='paid' AND refund_requested_at IS NULL
              AND paid_at>=:cutoff {bot_filter}""",
        params,
    ) or {}
    refund_row = await db.read(
        f"""SELECT
                COUNT(*) AS refunded_orders,
                COALESCE(SUM(amount_stars), 0) AS refunded_stars
            FROM orders
            WHERE provider='stars' AND is_test=0 AND status='refunded'
              AND COALESCE(paid_at, created_at)>=:cutoff {bot_filter}""",
        params,
    ) or {}
    cohort_row = await db.read(
        f"""SELECT
                COUNT(CASE WHEN (invoice_sent_at IS NOT NULL OR payment_url!='' OR checkout_id!='' OR paid_at IS NOT NULL)
                           THEN 1 END) AS issued_invoices,
                COUNT(CASE WHEN (invoice_sent_at IS NOT NULL OR payment_url!='' OR checkout_id!='' OR paid_at IS NOT NULL)
                            AND status='paid' AND refund_requested_at IS NULL THEN 1 END) AS paid_from_issued,
                COUNT(CASE WHEN status='pending' THEN 1 END) AS pending_orders
            FROM orders
            WHERE provider='stars' AND is_test=0 AND created_at>=:cutoff {bot_filter}""",
        params,
    ) or {}
    paid_orders = int(paid_row.get('paid_orders') or 0)
    gross_stars = int(paid_row.get('gross_stars') or 0)
    issued = int(cohort_row.get('issued_invoices') or 0)
    paid_from_issued = int(cohort_row.get('paid_from_issued') or 0)
    return {
        'paid_orders': paid_orders,
        'unique_buyers': int(paid_row.get('unique_buyers') or 0),
        'gross_stars': gross_stars,
        'avg_check_stars': round(gross_stars / paid_orders, 1) if paid_orders else None,
        'approx_rub': round(gross_stars * star_rub, 2),
        'approx_usd': round(gross_stars * rates['star_usd'], 2),
        'star_rub': round(star_rub, 4),
        'refunded_orders': int(refund_row.get('refunded_orders') or 0),
        'refunded_stars': int(refund_row.get('refunded_stars') or 0),
        'issued_invoices': issued,
        'paid_from_issued': paid_from_issued,
        'invoice_conversion': round(paid_from_issued / issued * 100, 1) if issued else None,
        'pending_orders': int(cohort_row.get('pending_orders') or 0),
        'star_usd': rates['star_usd'],
        'usd_rub': rates['usd_rub'],
    }


async def receiver_window_totals(db: Database, bot_id: int) -> dict:
    """Return today (UTC) and last 7 days Stars payment totals for a receiver card."""
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec='seconds')
    d7_start = report_cutoff(7)
    row = await db.read(
        """SELECT
               COUNT(CASE WHEN paid_at>=:today THEN 1 END) AS today_orders,
               COALESCE(SUM(CASE WHEN paid_at>=:today THEN amount_stars ELSE 0 END), 0) AS today_stars,
               COUNT(CASE WHEN paid_at>=:d7 THEN 1 END) AS d7_orders,
               COALESCE(SUM(CASE WHEN paid_at>=:d7 THEN amount_stars ELSE 0 END), 0) AS d7_stars
           FROM orders
           WHERE provider='stars' AND is_test=0 AND payment_bot_id=:bot_id
             AND status='paid' AND refund_requested_at IS NULL AND paid_at>=:d7""",
        {'bot_id': bot_id, 'today': today_start, 'd7': d7_start},
    ) or {}
    return {
        'today_orders': int(row.get('today_orders') or 0),
        'today_stars': int(row.get('today_stars') or 0),
        'd7_orders': int(row.get('d7_orders') or 0),
        'd7_stars': int(row.get('d7_stars') or 0),
    }


async def receiver_transactions(db: Database, bot_id: int, *, limit: int = 8, offset: int = 0) -> list[dict]:
    """Return paginated transaction log entries linked safely to orders."""
    return await db.read(
        """SELECT t.*, o.status AS order_status, o.user_id AS order_user_id, o.title AS order_title
           FROM stars_transaction_log t
           LEFT JOIN orders o ON o.id=t.order_id AND o.provider='stars' AND o.payment_bot_id=t.bot_id
           WHERE t.bot_id=?
           ORDER BY t.tx_date DESC, t.tx_id DESC
           LIMIT ? OFFSET ?""",
        (bot_id, limit, offset),
        many=True,
    )


async def all_receivers_overview(db: Database) -> dict:
    """Aggregate cached balances, holds, and sync health across main bot and receivers."""
    receivers = await db.read('SELECT * FROM stars_receivers ORDER BY status=\'active\' DESC, created_at ASC', many=True)
    main_state = await db.read('SELECT * FROM stars_sync_state WHERE bot_id=0')
    main_orders = await db.read(
        "SELECT COUNT(*) AS n FROM orders WHERE provider='stars' AND payment_bot_id=0 AND status IN ('paid','pending','expired','refunded')"
    ) or {}
    main_hold = await hold_estimate(db, 0)
    total_stars = 0
    has_any_balance = False
    avail_total = 0
    hold_total = 0
    hold_complete = True
    latest_sync = main_hold['last_sync_at']
    main_included = main_hold['total_stars'] is not None
    if main_included:
        has_any_balance = True
        total_stars += main_hold['total_stars']
        if main_hold['enough_data']:
            avail_total += main_hold['available_est'] or 0
            hold_total += main_hold['hold_est'] or 0
        else:
            hold_complete = False

    cards = []
    active_count = 0
    for rec in receivers:
        if rec['status'] == 'active' and rec['configured']:
            active_count += 1
        est = await hold_estimate(db, rec['bot_id'])
        if est['total_stars'] is not None:
            has_any_balance = True
            total_stars += est['total_stars']
            if est['enough_data']:
                avail_total += est['available_est'] or 0
                hold_total += est['hold_est'] or 0
            else:
                hold_complete = False
        if est['last_sync_at'] and (not latest_sync or est['last_sync_at'] > latest_sync):
            latest_sync = est['last_sync_at']
        cards.append({**rec, 'hold': est})

    return {
        'total_stars': total_stars if has_any_balance else None,
        'available_est': avail_total if (has_any_balance and hold_complete) else None,
        'hold_est': hold_total if (has_any_balance and hold_complete) else None,
        'main_included': main_included,
        'main_has_history': bool(main_orders.get('n')),
        'main_hold': main_hold,
        'main_state': main_state,
        'receivers': cards,
        'receiver_count': len(cards),
        'active_count': active_count,
        'last_sync_at': latest_sync,
    }


def calculate_unit_economics(net_income_rub: float, users: int, buyers: int) -> dict:
    """Compute cohort ARPU, ARPPU, and buyer conversion percentage."""
    return {
        'arpu': round(net_income_rub / users, 2) if users else None,
        'arppu': round(net_income_rub / buyers, 2) if buyers else None,
        'conversion': round(buyers / users * 100, 2) if users else None,
    }


async def cohort_unit_economics(db: Database, days: int | None, *, source: str = 'all') -> dict:
    """Compute ARPU/ARPPU strictly for the cohort of users who first started in the period.

    Numerator (estimated owner net income in RUB) and denominator (cohort users/buyers)
    are derived from the exact same user cohort and period window.
    """
    cutoff = report_cutoff(days)
    rates = await revenue_rates(db)
    user_filter = (
        "AND COALESCE(u.source_kind, '') != 'partner'" if source == 'owner'
        else "AND u.source_kind = 'partner'" if source == 'partner'
        else ''
    )
    order_filter = (
        'AND o.partner_id IS NULL' if source == 'owner'
        else 'AND o.partner_id IS NOT NULL' if source == 'partner'
        else ''
    )
    net_expr = net_revenue_sql('o')
    owner_rub_expr = (
        f"CASE WHEN o.provider='stars' "
        f"THEN (o.amount_stars - CASE WHEN o.partner_id IS NOT NULL THEN COALESCE(o.partner_stars, 0) ELSE 0 END) "
        f"* :star_usd * :usd_rub "
        f"ELSE ({net_expr}) - CASE WHEN o.partner_id IS NOT NULL THEN COALESCE(o.partner_rub, 0) ELSE 0 END END"
    )
    row = await db.read(
        f"""WITH cohort AS (
                SELECT u.user_id, u.first_start_at
                FROM users u
                WHERE u.first_start_at IS NOT NULL AND u.first_start_at >= :cutoff
                  AND {non_test_user_sql('u')} {user_filter}
            ),
            cohort_orders AS (
                SELECT o.user_id,
                       o.provider,
                       o.amount_stars,
                       ({owner_rub_expr}) AS owner_income_rub
                FROM orders o
                JOIN cohort c ON c.user_id = o.user_id
                WHERE o.status = 'paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
                  AND o.paid_at IS NOT NULL AND o.paid_at >= :cutoff AND o.paid_at >= c.first_start_at
                  {order_filter}
            )
            SELECT
                (SELECT COUNT(*) FROM cohort) AS users,
                COUNT(DISTINCT user_id) AS buyers,
                COUNT(*) AS paid_orders,
                COALESCE(SUM(owner_income_rub), 0) AS net_income_rub,
                COALESCE(SUM(CASE WHEN provider='stars' THEN amount_stars ELSE 0 END), 0) AS gross_stars
            FROM cohort_orders""",
        {'cutoff': cutoff, **rates},
    ) or {}
    users = int(row.get('users') or 0)
    buyers = int(row.get('buyers') or 0)
    paid_orders = int(row.get('paid_orders') or 0)
    net_income_rub = round(float(row.get('net_income_rub') or 0.0), 2)
    metrics = calculate_unit_economics(net_income_rub, users, buyers)
    return {
        'users': users,
        'buyers': buyers,
        'paid_orders': paid_orders,
        'net_income_rub': net_income_rub,
        'gross_stars': int(row.get('gross_stars') or 0),
        'avg_check_rub': round(net_income_rub / paid_orders, 2) if paid_orders else None,
        **metrics,
        'star_usd': rates['star_usd'],
        'usd_rub': rates['usd_rub'],
    }
