"""Acquisition funnel and product reports backed by recorded Telegram events."""
from __future__ import annotations

import asyncio
import re
import statistics
from datetime import datetime, timezone
from time import time

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardMarkup

from .db import (
    DEFAULT_SETTINGS, Database, commercial_order_sql, in_seconds,
    non_test_user_exists_sql, non_test_user_sql, now,
)
from .experiments import exposure_con
from .storefront import LAYOUT_LABELS, POST_LAYOUT, storefront_experiment_for, storefront_layout_for

TOUCH_WINDOW_DAYS = 30
START_TOKEN = re.compile(r'g_([a-f0-9]{32})\Z')
PERMANENT_BLOCK_UNTIL = '9999-12-31T23:59:59+00:00'
_PERMANENT_ERROR_PATTERNS = (
    'bot was blocked',
    'user is deactivated',
    'chat not found',
    'user not found',
    "bot can't initiate",
)


def is_permanent_delivery_error(exc: Exception) -> bool:
    """Return True when Telegram permanently rejects DMs to this user."""
    if isinstance(exc, TelegramForbiddenError):
        return True
    if isinstance(exc, TelegramBadRequest):
        msg = str(exc).lower()
        return any(pattern in msg for pattern in _PERMANENT_ERROR_PATTERNS)
    return False


def is_blocked_sql(alias: str = 'u') -> str:
    """SQL predicate matching users who blocked the bot or permanently failed DM delivery."""
    return (
        f"(COALESCE({alias}.bot_blocked_at,'')!='' "
        f"OR COALESCE({alias}.promo_push_retry_at,'')>='9999-' "
        f"OR COALESCE({alias}.review_push_retry_at,'')>='9999-')"
    )


def hot_abandoners_sql(alias: str = 'u') -> str:
    """SQL predicate matching reachable users who reached checkout/created an order without buying."""
    return (
        f"NOT {is_blocked_sql(alias)} "
        f"AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.user_id={alias}.user_id "
        f"AND o.status='paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL) "
        f"AND (EXISTS (SELECT 1 FROM orders o WHERE o.user_id={alias}.user_id "
        f"AND {commercial_order_sql('o')} AND o.status IN ('pending','expired','failed')) "
        f"OR EXISTS (SELECT 1 FROM screen_views sv WHERE sv.user_id={alias}.user_id "
        "AND sv.screen_key='checkout'))"
    )


async def mark_permanent_delivery_block(db: Database, user_id: int, *, source: str = 'push_error') -> None:
    """Suppress future promo/review/reminder dispatches after a permanent Telegram block."""
    timestamp = now()
    await db.execute(
        """UPDATE users SET
               promo_push_retry_at=?,
               review_push_retry_at=?,
               bot_blocked_at=COALESCE(NULLIF(bot_blocked_at, ''), ?),
               bot_blocked_source=CASE
                   WHEN ?='my_chat_member' OR COALESCE(NULLIF(bot_blocked_at, ''), '')=''
                   THEN ? ELSE bot_blocked_source END
           WHERE user_id=?""",
        (PERMANENT_BLOCK_UNTIL, PERMANENT_BLOCK_UNTIL, timestamp, source, source, user_id),
    )


async def mark_user_unblocked(db: Database, user_id: int) -> None:
    """Clear permanent block markers when a user unblocks/restarts the bot in private chat."""
    timestamp = now()
    await db.execute(
        """UPDATE users SET
               bot_blocked_at=NULL,
               bot_blocked_source='',
               bot_unblocked_at=?,
               promo_push_retry_at=CASE WHEN COALESCE(promo_push_retry_at,'')>='9999-' THEN NULL ELSE promo_push_retry_at END,
               review_push_retry_at=CASE WHEN COALESCE(review_push_retry_at,'')>='9999-' THEN NULL ELSE review_push_retry_at END
           WHERE user_id=?
             AND (COALESCE(bot_blocked_at,'')!=''
                  OR COALESCE(promo_push_retry_at,'')>='9999-'
                  OR COALESCE(review_push_retry_at,'')>='9999-')""",
        (timestamp, user_id),
    )


def report_cutoff(days: int | None) -> str:
    return in_seconds(-days * 86400) if days is not None else ''


def request_cutoff(days: int | None) -> int:
    return int(time()) - days * 86400 if days is not None else 0


def latest_greeting_touch(con, user_id: int):
    return con.execute("""SELECT id,engaged_at FROM greeting_events WHERE user_id=?
        AND (sent_at IS NOT NULL OR bot_started_at IS NOT NULL)
        AND COALESCE(touched_at,bot_started_at,engaged_at,sent_at)>=?
        ORDER BY (engaged_at IS NOT NULL OR bot_started_at IS NOT NULL) DESC,
            COALESCE(touched_at,bot_started_at,engaged_at,sent_at) DESC,
            requested_at DESC,rowid DESC LIMIT 1""",
        (user_id, in_seconds(-TOUCH_WINDOW_DAYS * 86400))).fetchone()


def is_paying_or_refunded_con(con, user_id: int) -> bool:
    return bool(con.execute(
        "SELECT 1 FROM orders WHERE user_id=? AND provider!='admin' AND status IN ('paid','refunded') LIMIT 1",
        (user_id,),
    ).fetchone())


def iso_unix(value: str | None) -> int | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def eligible_partner_event_con(con, user_id: int, event_id: str, first_start_at: str | None) -> int | None:
    timestamp = int(time())
    row = con.execute("""SELECT e.partner_id, e.requested_at FROM greeting_events e
        JOIN welcome_channels c ON c.chat_id=e.chat_id AND c.partner_id=e.partner_id
        JOIN partners p ON p.user_id=e.partner_id
        WHERE e.id=? AND e.user_id=? AND e.requested_at BETWEEN ? AND ?
          AND c.owner_type='partner' AND p.status='active'""",
        (event_id, user_id, timestamp - TOUCH_WINDOW_DAYS * 86400, timestamp)).fetchone()
    if not row:
        return None
    started_unix = iso_unix(first_start_at)
    if started_unix is not None and started_unix < row['requested_at'] - 5:
        return None
    return row['partner_id']


def _lock_user_source_con(con, user_id: int, event_id: str | None = None, *, window_days: int = TOUCH_WINDOW_DAYS):
    """Lock first acquisition source (owner or active partner) without stealing existing/paying users."""
    user = con.execute('SELECT first_start_at,source_kind,source_locked_until FROM users WHERE user_id=?', (user_id,)).fetchone()
    if not user:
        return
    timestamp = now()
    if user['source_kind'] and (user['source_locked_until'] or '') > timestamp:
        return
    if is_paying_or_refunded_con(con, user_id):
        con.execute(
            "UPDATE users SET source_kind='owner', source_partner_id=NULL, source_locked_until=? WHERE user_id=?",
            (in_seconds(window_days * 86400), user_id),
        )
        return
    partner_id = eligible_partner_event_con(con, user_id, event_id, user['first_start_at']) if event_id else None
    lock_until = in_seconds(window_days * 86400)
    if partner_id is not None:
        con.execute(
            "UPDATE users SET source_kind='partner', source_partner_id=?, source_locked_until=? WHERE user_id=?",
            (partner_id, lock_until, user_id),
        )
    elif not user['source_kind']:
        con.execute(
            "UPDATE users SET source_kind='owner', source_partner_id=NULL, source_locked_until=? WHERE user_id=?",
            (lock_until, user_id),
        )


async def record_engagement(db: Database, user_id: int, payload: str = '', *, started: bool = False):
    match = START_TOKEN.fullmatch(payload)
    timestamp = now()
    touched_at = datetime.now(timezone.utc).isoformat(timespec='microseconds')
    if match:
        cutoff_unix = request_cutoff(TOUCH_WINDOW_DAYS)
        now_unix = int(time())

        def record_token(con):
            # Receiving the private link also proves delivery if a click races the send acknowledgement.
            # Old delivered greetings can start a new chat attribution window, while only fresh (<=30d)
            # requests can record bot_started_at or claim a partner acquisition source.
            con.execute("""UPDATE greeting_events SET sent_at=COALESCE(sent_at,?),
                engaged_at=COALESCE(engaged_at,?),touched_at=?,
                bot_started_at=CASE WHEN requested_at BETWEEN ? AND ? THEN COALESCE(bot_started_at,?) ELSE bot_started_at END
                WHERE id=? AND user_id=?
                AND (sent_at IS NOT NULL OR requested_at BETWEEN ? AND ?)""",
                (timestamp, timestamp, touched_at, cutoff_unix, now_unix, timestamp if started else None,
                 match[1], user_id, cutoff_unix, now_unix))
            if started:
                _lock_user_source_con(con, user_id, match[1])

        await db.atomic(record_token)
        return

    if started:
        now_unix = int(time())

        def record_start(con):
            candidate = con.execute(
                """SELECT id FROM greeting_events WHERE user_id=? AND requested_at BETWEEN ? AND ?
                   ORDER BY requested_at DESC,rowid DESC LIMIT 1""",
                (user_id, now_unix - TOUCH_WINDOW_DAYS * 86400, now_unix),
            ).fetchone()
            if candidate:
                con.execute("""UPDATE greeting_events SET bot_started_at=COALESCE(bot_started_at,?),
                    engaged_at=CASE WHEN sent_at IS NOT NULL THEN COALESCE(engaged_at,?) ELSE engaged_at END,
                    touched_at=? WHERE id=?""",
                    (timestamp, timestamp, touched_at, candidate['id']))
            _lock_user_source_con(con, user_id, candidate['id'] if candidate else None)

        await db.atomic(record_start)
        return

    # Avoid acquiring an exclusive write lock if there are no unengaged events to touch.
    unengaged = await db.read(
        """SELECT id FROM greeting_events WHERE user_id=? AND sent_at IS NOT NULL
           AND engaged_at IS NULL AND COALESCE(touched_at, engaged_at, sent_at)>=?
           LIMIT 1""",
        (user_id, in_seconds(-TOUCH_WINDOW_DAYS * 86400)),
    )
    if not unengaged:
        return

    def record(con):
        candidate = latest_greeting_touch(con, user_id)
        if candidate and not candidate['engaged_at']:
            con.execute('UPDATE greeting_events SET engaged_at=?,touched_at=? WHERE id=? AND sent_at IS NOT NULL',
                        (timestamp, touched_at, candidate['id']))
    await db.atomic(record)


async def funnel_summary(db: Database, days: int | None, chat_id: int | None = None):
    cutoff = request_cutoff(days)
    return await db.read(f"""WITH cohort AS (
        SELECT e.user_id,MAX(e.sent_at IS NOT NULL) AS delivered,MAX(e.engaged_at IS NOT NULL) AS engaged,
            MAX(e.sent_at IS NOT NULL AND EXISTS (
                SELECT 1 FROM orders o WHERE o.greeting_event_id=e.id AND o.status='paid'
                    AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL)) AS bought,
            MAX(e.engaged_at IS NOT NULL AND EXISTS (
                SELECT 1 FROM orders o WHERE o.greeting_event_id=e.id AND o.status='paid'
                    AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL AND o.created_at>=e.engaged_at)) AS engaged_bought
        FROM greeting_events e WHERE requested_at>=? AND (? IS NULL OR chat_id=?)
          AND {non_test_user_exists_sql('e.user_id')}
        GROUP BY e.user_id
    )
    SELECT COUNT(*) AS requested,COALESCE(SUM(delivered),0) AS delivered,
        COALESCE(SUM(engaged),0) AS engaged,COALESCE(SUM(bought),0) AS bought,
        COALESCE(SUM(engaged_bought),0) AS engaged_bought FROM cohort""", (cutoff, chat_id, chat_id))


async def product_sales(db: Database, days: int | None, limit: int, offset: int, *, chat_id: int | None = None,
                        source: str = 'all', partner_id: int | None = None):
    source_filter = (
        'AND o.partner_id=:partner_id' if partner_id is not None
        else 'AND o.partner_id IS NULL' if source == 'owner'
        else 'AND o.partner_id IS NOT NULL' if source == 'partner'
        else ''
    )
    return await db.read(f"""WITH sold AS (
        SELECT t.id,COALESCE(t.title,o.title) AS title,COUNT(*) AS sales,COUNT(DISTINCT o.user_id) AS buyers,
            SUM(CASE WHEN o.provider='stars' THEN o.amount_stars ELSE 0 END) AS stars,
            SUM(CASE WHEN o.provider!='stars' THEN o.amount_rub ELSE 0 END) AS rub
        FROM orders o LEFT JOIN tariffs t ON t.id=o.tariff_id
        WHERE o.status='paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL AND o.paid_at>=:cutoff
          {source_filter}
          AND (:chat_id IS NULL OR EXISTS (
            SELECT 1 FROM greeting_events e WHERE e.id=o.greeting_event_id AND e.user_id=o.user_id AND e.chat_id=:chat_id
          ))
        GROUP BY t.id,COALESCE(t.title,o.title)
    )
    SELECT * FROM sold
    UNION ALL
    SELECT t.id,t.title,0,0,0,0 FROM tariffs t WHERE :chat_id IS NOT NULL AND t.active=1
        AND NOT EXISTS (SELECT 1 FROM sold WHERE sold.id=t.id)
    ORDER BY sales DESC,title,id LIMIT :limit OFFSET :offset""",
        {'cutoff': report_cutoff(days), 'chat_id': chat_id, 'partner_id': partner_id,
         'limit': limit, 'offset': offset}, many=True)

CAMPAIGNS = {
    'promo': '🎁 Пуш с промокодом',
    'promo_exp': '⏳ Сгорание промокода',
    'winback': '🔥 Вторая волна (Winback)',
    'micro_offer': '⭐ Скрытый микрооффер',
    'cold_nudge': '⚡ Старт без выбора',
    'review': '⭐ Пуш с отзывом',
    'cart': '🛒 Брошенная оплата',
    'view': '👀 Просмотр товара',
    'post_join': '⬆️ Апгрейд после входа',
    'pre_expiry': '⏳ Дожим перед окончанием',
    'expired': '🔄 Дожим после окончания',
}
CAMPAIGN_WINDOW_DAYS = 7
CAMPAIGN_TARGET = (
    r'(?:catalog|tariff:[0-9]{1,16}|pay_options:[0-9]{1,16}|up_pay_options:[0-9]{1,16}'
    r'|claim_promo:[A-Z0-9_]{1,28}|claim_tariff:[0-9]{1,16}:[A-Z0-9_]{1,28}'
    r'|claim_pay:[0-9]{1,16}:[A-Z0-9_]{1,28})'
)
CAMPAIGN_CALLBACK = re.compile(rf'd:([0-9]{{1,19}}):({CAMPAIGN_TARGET})\Z')


MARKETING_COOLDOWN_MINUTES = 45


def marketing_ready_sql(user_id_sql: str) -> str:
    return f"""NOT EXISTS (
        SELECT 1 FROM campaign_touches recent
        WHERE recent.user_id={user_id_sql}
          AND COALESCE(recent.sent_at, recent.prepared_at)>
              strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now', '-{MARKETING_COOLDOWN_MINUTES} minutes')
    )"""


async def claim_marketing_touch(db: Database, user_id: int, campaign: str, claim_sql: str = '', params=()) -> int | None:
    """Check the shared cooldown, claim the stage, and reserve delivery in one transaction."""
    def claim(con):
        if not con.execute(f'SELECT {marketing_ready_sql("?")}', (user_id,)).fetchone()[0]:
            return None
        if claim_sql and not con.execute(claim_sql, params).rowcount:
            return None
        return con.execute(
            'INSERT INTO campaign_touches (user_id,campaign,prepared_at) VALUES(?,?,?)',
            (user_id, campaign, now()),
        ).lastrowid

    return await db.atomic(claim)


async def discard_marketing_touch(db: Database, touch_id: int):
    await db.execute(
        'DELETE FROM campaign_touches WHERE id=? AND sent_at IS NULL AND clicked_at IS NULL', (touch_id,),
    )


async def prepare_campaign(db: Database, user_id: int, campaign: str, markup: InlineKeyboardMarkup):
    def create(con):
        return con.execute("""INSERT INTO campaign_touches (user_id,campaign,prepared_at)
            VALUES(?,?,?)""", (user_id, campaign, now())).lastrowid

    touch_id = await db.atomic(create)
    return touch_id, tracked_campaign_markup(touch_id, markup)


def tracked_campaign_markup(touch_id: int, markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    rows = []
    for row in markup.inline_keyboard:
        buttons = []
        for button in row:
            if button.callback_data and re.fullmatch(CAMPAIGN_TARGET, button.callback_data):
                callback = f'd:{touch_id}:{button.callback_data}'
                if len(callback.encode('utf-8')) <= 64:
                    button = button.model_copy(update={'callback_data': callback})
            buttons.append(button)
        rows.append(buttons)
    return markup.model_copy(update={'inline_keyboard': rows})


async def campaign_delivered(db: Database, touch_id: int):
    await db.execute('UPDATE campaign_touches SET sent_at=COALESCE(sent_at,?) WHERE id=?', (now(), touch_id))


async def campaign_click(db: Database, user_id: int, touch_id: int):
    timestamp = now()
    return await db.execute("""UPDATE campaign_touches SET sent_at=COALESCE(sent_at,prepared_at),
        clicked_at=CASE WHEN prepared_at>=? THEN ? ELSE clicked_at END WHERE id=? AND user_id=?""",
        (in_seconds(-CAMPAIGN_WINDOW_DAYS * 86400), timestamp, touch_id, user_id))


async def attribute_campaign_order(db: Database, order_id: str):
    cutoff = in_seconds(-CAMPAIGN_WINDOW_DAYS * 86400)
    await db.execute("""INSERT INTO campaign_orders(order_id,touch_id,clicked_at)
        SELECT o.id,c.id,c.clicked_at FROM orders o JOIN campaign_touches c ON c.user_id=o.user_id
        WHERE o.id=? AND o.status='pending' AND o.order_kind!='micro_offer' AND o.refund_requested_at IS NULL
          AND o.invoice_sent_at IS NULL AND o.invoice_sending_at IS NULL
          AND o.payment_url='' AND o.external_id='' AND o.checkout_id=''
          AND c.clicked_at>=? AND c.sent_at>=? AND c.clicked_at>=c.sent_at
        ORDER BY c.clicked_at DESC,c.id DESC LIMIT 1
        ON CONFLICT(order_id) DO UPDATE SET touch_id=excluded.touch_id,clicked_at=excluded.clicked_at""",
        (order_id, cutoff, cutoff))


async def campaign_summary(db: Database, days: int | None):
    rates = await revenue_rates(db)
    net_expr = net_revenue_sql('o')
    return await db.read(f"""WITH touches AS (
        SELECT *, datetime(sent_at, :window) AS attribution_deadline
        FROM campaign_touches ct WHERE ct.sent_at>=:cutoff AND {non_test_user_exists_sql('ct.user_id')}
    )
        SELECT c.campaign,
        COUNT(DISTINCT c.user_id) AS sent,
        COUNT(DISTINCT CASE WHEN (
            datetime(c.clicked_at) BETWEEN datetime(c.sent_at) AND c.attribution_deadline
            OR o.id IS NOT NULL) THEN c.user_id END) AS clicked,
        COUNT(DISTINCT o.user_id) AS buyers, COUNT(DISTINCT o.id) AS orders,
        COALESCE(SUM(CASE WHEN o.provider='stars' THEN o.amount_stars END),0) AS stars,
        COALESCE(SUM(CASE WHEN o.provider!='stars' THEN o.amount_rub END),0) AS rub,
        COALESCE(SUM(CASE WHEN o.provider!='stars' THEN {net_expr} ELSE 0 END),0) AS rub_net
        FROM touches c
        LEFT JOIN campaign_orders a ON a.touch_id=c.id
        LEFT JOIN orders o ON o.id=a.order_id AND o.user_id=c.user_id
          AND o.status='paid' AND o.refund_requested_at IS NULL AND {commercial_order_sql('o')}
          AND datetime(a.clicked_at) BETWEEN datetime(c.sent_at) AND c.attribution_deadline
          AND datetime(o.paid_at) BETWEEN datetime(a.clicked_at) AND c.attribution_deadline
        GROUP BY c.campaign""",
        {'window': f'+{CAMPAIGN_WINDOW_DAYS} days', 'cutoff': report_cutoff(days), **rates}, many=True)


async def checkout_summary(db: Database, days: int | None, *, source: str = 'all'):
    cutoff = report_cutoff(days)
    user_filter = (
        "AND source_kind!='partner'" if source == 'owner'
        else "AND source_kind='partner'" if source == 'partner'
        else ''
    )
    order_filter = (
        'AND o.partner_id IS NULL' if source == 'owner'
        else 'AND o.partner_id IS NOT NULL' if source == 'partner'
        else ''
    )
    return await db.read(f"""WITH started AS (
        SELECT user_id, first_start_at, last_viewed_at FROM users WHERE first_start_at>=? AND COALESCE(is_test, 0)=0 {user_filter}
    ), checkout AS (
        SELECT o.user_id, MAX(o.status='paid' AND o.refund_requested_at IS NULL) AS bought
        FROM orders o JOIN started u ON u.user_id=o.user_id
        WHERE o.created_at>=u.first_start_at AND {commercial_order_sql('o')} {order_filter}
          AND (o.invoice_sent_at IS NOT NULL OR o.payment_url!='' OR o.external_id!=''
            OR o.checkout_id!='' OR o.paid_at IS NOT NULL OR o.status='review')
        GROUP BY o.user_id
    ) SELECT (SELECT COUNT(*) FROM started) AS started,
        (SELECT COUNT(*) FROM started WHERE last_viewed_at>=first_start_at) AS viewed,
        COUNT(*) AS checkout,
        COALESCE(SUM(bought),0) AS bought FROM checkout""", (cutoff,))


# Include historically settled refunds when finding the first payment, but
# exclude them from the reported counts and amounts.
_PAYMENT_NUMBERS = f"""SELECT o.user_id,o.tariff_id,o.title,o.greeting_event_id,o.created_at,o.paid_at,
    o.status,o.refund_requested_at,o.provider,o.amount_stars,o.amount_rub,o.partner_id,o.is_test,
    ROW_NUMBER() OVER (
    PARTITION BY o.user_id ORDER BY o.paid_at,o.created_at,o.rowid
) AS payment_number FROM orders o
WHERE {commercial_order_sql('o')} AND o.status IN ('paid','refunded') AND o.paid_at IS NOT NULL"""


async def payment_breakdown(db: Database, days: int | None, *, source: str = 'all', partner_id: int | None = None):
    source_filter = (
        'AND partner_id=:partner_id' if partner_id is not None
        else 'AND partner_id IS NULL' if source == 'owner'
        else 'AND partner_id IS NOT NULL' if source == 'partner'
        else ''
    )
    return await db.read(f"""WITH numbered AS ({_PAYMENT_NUMBERS})
        SELECT CASE WHEN payment_number=1 THEN 'first' ELSE 'repeat' END AS stage,
               COUNT(*) AS payments, COUNT(DISTINCT user_id) AS buyers,
               COALESCE(SUM(CASE WHEN provider='stars' THEN amount_stars END),0) AS stars,
               COALESCE(SUM(CASE WHEN provider!='stars' THEN amount_rub END),0) AS rub
        FROM numbered WHERE paid_at>=:cutoff AND status='paid' AND refund_requested_at IS NULL {source_filter}
        GROUP BY stage""", {'cutoff': report_cutoff(days), 'partner_id': partner_id}, many=True)


async def acquisition_summary(db: Database, days: int | None, chat_id: int | None = None,
                              *, source: str = 'all', partner_id: int | None = None):
    source_filter = (
        'AND e.partner_id=:partner_id' if partner_id is not None
        else 'AND e.partner_id IS NULL' if source == 'owner'
        else 'AND e.partner_id IS NOT NULL' if source == 'partner'
        else ''
    )
    return await db.read(f"""WITH requests AS (
        SELECT e.id,e.user_id,e.sent_at,e.bot_started_at FROM greeting_events e
        WHERE e.requested_at>=:cutoff AND (:chat_id IS NULL OR e.chat_id=:chat_id) AND {non_test_user_exists_sql('e.user_id')} {source_filter}
    ), numbered AS ({_PAYMENT_NUMBERS}), cohort AS (
        SELECT user_id, MAX(sent_at IS NOT NULL) AS delivered, MAX(bot_started_at IS NOT NULL) AS started
        FROM requests GROUP BY user_id
    ), issued AS (
        SELECT COUNT(DISTINCT r.user_id) AS buyers
        FROM requests r JOIN orders o ON o.greeting_event_id=r.id AND o.user_id=r.user_id
        WHERE r.bot_started_at IS NOT NULL AND o.created_at>=r.bot_started_at AND {commercial_order_sql('o')}
          AND (o.invoice_sent_at IS NOT NULL OR o.payment_url!='' OR o.external_id!=''
            OR o.checkout_id!='' OR o.paid_at IS NOT NULL OR o.status='review')
    ), paid AS (
        SELECT COUNT(DISTINCT o.user_id) AS buyers,
            COUNT(DISTINCT CASE WHEN o.payment_number=1 THEN o.user_id END) AS first_buyers,
            COUNT(DISTINCT CASE WHEN o.payment_number>1 THEN o.user_id END) AS repeat_buyers,
            COUNT(CASE WHEN o.payment_number>1 THEN 1 END) AS repeat_payments
        FROM requests r JOIN numbered o ON o.greeting_event_id=r.id AND o.user_id=r.user_id
        WHERE r.bot_started_at IS NOT NULL AND o.created_at>=r.bot_started_at
          AND o.status='paid' AND o.refund_requested_at IS NULL
    )
    SELECT (SELECT COUNT(*) FROM requests) AS requests, COUNT(*) AS applicants,
        COALESCE(SUM(delivered),0) AS delivered, COALESCE(SUM(started),0) AS started,
        (SELECT buyers FROM issued) AS issued, (SELECT buyers FROM paid) AS buyers,
        (SELECT first_buyers FROM paid) AS first_buyers, (SELECT repeat_buyers FROM paid) AS repeat_buyers,
        (SELECT repeat_payments FROM paid) AS repeat_payments
    FROM cohort""", {'cutoff': request_cutoff(days), 'chat_id': chat_id, 'partner_id': partner_id})


def _partner_rate_settings_sql() -> str:
    return (
        "SELECT key,value FROM settings WHERE key IN ("
        "'partner_sbp_fee_pct','partner_merchant001_fee_pct','partner_crypto_fee_pct','partner_star_usd','partner_usd_rub')"
    )


def _float_cfg(values: dict[str, str], key: str, default: float) -> float:
    try:
        return float(values.get(key) or default)
    except (TypeError, ValueError):
        return default


def partner_balance_con(con, partner_id: int, timestamp: str) -> dict:
    accrued = con.execute("""SELECT
        COALESCE(SUM(partner_rub), 0) AS earned_rub,
        COALESCE(SUM(partner_stars), 0) AS earned_stars,
        COALESCE(SUM(CASE WHEN COALESCE(partner_available_at, paid_at, '') <= :now
                          THEN partner_rub END), 0) AS unlocked_rub,
        COALESCE(SUM(CASE WHEN COALESCE(partner_available_at, paid_at, '') <= :now
                          THEN partner_stars END), 0) AS unlocked_stars,
        COALESCE(SUM(CASE WHEN COALESCE(partner_available_at, paid_at, '') > :now
                          THEN partner_stars END), 0) AS hold_stars,
        MIN(CASE WHEN COALESCE(partner_available_at, paid_at, '') > :now AND partner_rub > 0
                 THEN partner_available_at END) AS next_rub_unlock_at,
        MIN(CASE WHEN COALESCE(partner_available_at, paid_at, '') > :now AND partner_stars > 0
                 THEN partner_available_at END) AS next_stars_unlock_at
        FROM orders WHERE partner_id=:partner AND status='paid' AND refund_requested_at IS NULL
          AND provider!='admin'""", {'now': timestamp, 'partner': partner_id}).fetchone()
    paid = con.execute("""SELECT COALESCE(SUM(amount_rub), 0) AS paid_rub,
        COALESCE(SUM(amount_stars), 0) AS paid_stars
        FROM partner_payouts WHERE partner_id=?""", (partner_id,)).fetchone()
    open_req = con.execute(
        "SELECT * FROM partner_payout_requests WHERE partner_id=? AND status='open' ORDER BY id DESC LIMIT 1",
        (partner_id,),
    ).fetchone()
    earned_rub = round(float(accrued['earned_rub'] or 0), 2)
    unlocked_rub = round(float(accrued['unlocked_rub'] or 0), 2)
    paid_rub = round(float(paid['paid_rub'] or 0), 2)
    unlocked_stars = int(accrued['unlocked_stars'] or 0)
    paid_stars = int(paid['paid_stars'] or 0)
    avail_rub = round(unlocked_rub - paid_rub, 2)
    if avail_rub == 0:
        avail_rub = 0.0
    next_candidates = [x for x in (accrued['next_rub_unlock_at'], accrued['next_stars_unlock_at']) if x]
    return {
        'earned_rub': earned_rub,
        'hold_rub': round(max(0.0, earned_rub - unlocked_rub), 2),
        'earned_stars': int(accrued['earned_stars'] or 0),
        'unlocked_stars': unlocked_stars,
        'hold_stars': int(accrued['hold_stars'] or 0),
        'paid_rub': paid_rub,
        'paid_stars': paid_stars,
        'available_rub': avail_rub,
        'available_stars': unlocked_stars - paid_stars,
        'next_rub_unlock_at': accrued['next_rub_unlock_at'],
        'next_stars_unlock_at': accrued['next_stars_unlock_at'],
        'next_unlock_at': min(next_candidates) if next_candidates else None,
        'open_request': dict(open_req) if open_req else None,
    }


async def partner_balance(db: Database, partner_id: int) -> dict:
    def read():
        with db.connect() as con:
            con.execute('BEGIN')
            return partner_balance_con(con, partner_id, now())

    return await asyncio.to_thread(read)


async def partner_dashboard_stats(db: Database, partner_id: int, days: int | None) -> dict:
    req_cutoff = request_cutoff(days)
    paid_cutoff = report_cutoff(days)
    rates = await revenue_rates(db)
    net_expr = net_revenue_sql('o')
    funnel = await db.read("""WITH requests AS (
        SELECT e.id,e.user_id,e.sent_at,e.bot_started_at FROM greeting_events e
        WHERE e.partner_id=:partner_id AND e.requested_at>=:req_cutoff
    ), cohort AS (
        SELECT user_id, MAX(sent_at IS NOT NULL) AS delivered, MAX(bot_started_at IS NOT NULL) AS started
        FROM requests GROUP BY user_id
    ), cohort_paid AS (
        SELECT COUNT(DISTINCT o.user_id) AS buyers
        FROM requests r JOIN orders o ON o.greeting_event_id=r.id AND o.user_id=r.user_id
        WHERE r.bot_started_at IS NOT NULL AND o.created_at>=r.bot_started_at
          AND o.partner_id=:partner_id AND o.status='paid' AND o.provider!='admin'
          AND o.refund_requested_at IS NULL
    )
    SELECT (SELECT COUNT(*) FROM requests) AS requests, COUNT(*) AS applicants,
        COALESCE(SUM(delivered),0) AS delivered, COALESCE(SUM(started),0) AS started,
        COALESCE((SELECT buyers FROM cohort_paid), 0) AS cohort_buyers
    FROM cohort""", {'partner_id': partner_id, 'req_cutoff': req_cutoff})
    fin = await db.read(f"""SELECT
        COUNT(*) AS orders,
        COUNT(DISTINCT o.user_id) AS buyers,
        COALESCE(SUM(CASE WHEN o.provider!='stars' THEN {net_expr} ELSE 0 END), 0) AS rub_net,
        COALESCE(SUM(o.partner_rub), 0) AS partner_rub,
        COALESCE(SUM(CASE WHEN o.provider='stars' THEN o.amount_stars ELSE 0 END), 0) AS stars_gross,
        COALESCE(SUM(o.partner_stars), 0) AS partner_stars,
        COUNT(CASE WHEN o.provider='cactuspay' AND o.cactus_fee_minor IS NULL THEN 1 END) AS cactus_pending
        FROM orders o
        WHERE o.partner_id=:partner_id AND o.status='paid' AND o.provider!='admin' AND o.refund_requested_at IS NULL
          AND o.paid_at>=:paid_cutoff""", {'partner_id': partner_id, 'paid_cutoff': paid_cutoff, **rates})
    refunds = await db.read("""SELECT
        COUNT(*) AS refunded_orders,
        COALESCE(SUM(CASE WHEN provider!='stars' THEN partner_rub ELSE 0 END), 0) AS refunded_rub,
        COALESCE(SUM(CASE WHEN provider='stars' THEN partner_stars ELSE 0 END), 0) AS refunded_stars
        FROM orders
        WHERE partner_id=? AND status='refunded' AND provider!='admin'
          AND COALESCE(paid_at, created_at)>=?""", (partner_id, paid_cutoff))
    orders = int(fin['orders'] or 0)
    buyers = int(fin['buyers'] or 0)
    rub_net = round(float(fin['rub_net'] or 0), 2)
    stars_gross = int(fin['stars_gross'] or 0)
    star_rub = rates['star_usd'] * rates['usd_rub']
    avg_check_rub = round((rub_net + stars_gross * star_rub) / orders, 2) if orders else None
    return {
        'requests': int(funnel['requests'] or 0),
        'applicants': int(funnel['applicants'] or 0),
        'delivered': int(funnel['delivered'] or 0),
        'started': int(funnel['started'] or 0),
        'cohort_buyers': int(funnel['cohort_buyers'] or 0),
        'orders': orders,
        'buyers': buyers,
        'repeat_orders': max(0, orders - buyers),
        'rub_net': rub_net,
        'partner_rub': round(float(fin['partner_rub'] or 0), 2),
        'stars_gross': stars_gross,
        'partner_stars': int(fin['partner_stars'] or 0),
        'cactus_pending': int(fin['cactus_pending'] or 0),
        'refunded_orders': int(refunds['refunded_orders'] or 0),
        'refunded_rub': round(float(refunds['refunded_rub'] or 0), 2),
        'refunded_stars': int(refunds['refunded_stars'] or 0),
        'avg_check_rub': avg_check_rub,
    }


async def partner_product_sales(db: Database, partner_id: int, days: int | None, limit: int, offset: int):
    rates = await revenue_rates(db)
    net_expr = net_revenue_sql('o')
    return await db.read(f"""SELECT t.id, COALESCE(t.title, o.title) AS title,
        COUNT(*) AS sales, COUNT(DISTINCT o.user_id) AS buyers,
        COALESCE(SUM(o.partner_rub), 0) AS partner_rub,
        COALESCE(SUM(o.partner_stars), 0) AS partner_stars,
        COALESCE(SUM(CASE WHEN o.provider!='stars' THEN {net_expr} ELSE 0 END), 0) AS net_rub
        FROM orders o LEFT JOIN tariffs t ON t.id=o.tariff_id
        WHERE o.partner_id=:partner_id AND o.status='paid' AND o.provider!='admin' AND o.refund_requested_at IS NULL
          AND o.paid_at>=:cutoff
        GROUP BY t.id, COALESCE(t.title, o.title)
        ORDER BY sales DESC, partner_rub DESC, partner_stars DESC, title
        LIMIT :limit OFFSET :offset""",
        {'partner_id': partner_id, 'cutoff': report_cutoff(days), 'limit': limit, 'offset': offset, **rates},
        many=True)


async def partner_channels_list(db: Database, partner_id: int):
    return await db.read("""SELECT c.*,
        (SELECT COUNT(DISTINCT e.user_id) FROM greeting_events e WHERE e.chat_id=c.chat_id AND e.partner_id=c.partner_id) AS applicants,
        (SELECT COUNT(DISTINCT e.user_id) FROM greeting_events e WHERE e.chat_id=c.chat_id AND e.partner_id=c.partner_id
         AND e.sent_at IS NOT NULL) AS delivered,
        (SELECT COUNT(DISTINCT e.user_id) FROM greeting_events e WHERE e.chat_id=c.chat_id AND e.partner_id=c.partner_id
         AND e.bot_started_at IS NOT NULL) AS started,
        (SELECT COUNT(*) FROM orders o JOIN greeting_events e ON e.id=o.greeting_event_id
         WHERE e.chat_id=c.chat_id AND o.partner_id=c.partner_id
           AND o.status='paid' AND o.refund_requested_at IS NULL AND o.provider!='admin') AS paid_orders,
        COALESCE((SELECT SUM(o.partner_rub) FROM orders o JOIN greeting_events e ON e.id=o.greeting_event_id
         WHERE e.chat_id=c.chat_id AND o.partner_id=c.partner_id
           AND o.status='paid' AND o.refund_requested_at IS NULL AND o.provider!='admin'), 0) AS partner_rub,
        COALESCE((SELECT SUM(o.partner_stars) FROM orders o JOIN greeting_events e ON e.id=o.greeting_event_id
         WHERE e.chat_id=c.chat_id AND o.partner_id=c.partner_id
           AND o.status='paid' AND o.refund_requested_at IS NULL AND o.provider!='admin'), 0) AS partner_stars
        FROM welcome_channels c WHERE c.partner_id=? AND c.owner_type='partner'
        ORDER BY c.title, c.chat_id""", (partner_id,), many=True)


async def revenue_rates(db: Database) -> dict[str, float]:
    cfg = {row['key']: row['value'] for row in await db.read(_partner_rate_settings_sql(), many=True)}
    return {
        'sbp_fee': _float_cfg(cfg, 'partner_sbp_fee_pct', float(DEFAULT_SETTINGS['partner_sbp_fee_pct'])),
        'merchant001_fee': _float_cfg(cfg, 'partner_merchant001_fee_pct', float(DEFAULT_SETTINGS['partner_merchant001_fee_pct'])),
        'crypto_fee': _float_cfg(cfg, 'partner_crypto_fee_pct', float(DEFAULT_SETTINGS['partner_crypto_fee_pct'])),
        'star_usd': _float_cfg(cfg, 'partner_star_usd', float(DEFAULT_SETTINGS['partner_star_usd'])),
        'usd_rub': _float_cfg(cfg, 'partner_usd_rub', float(DEFAULT_SETTINGS['partner_usd_rub'])),
    }


def net_revenue_sql(alias: str = '') -> str:
    p = f'{alias}.' if alias else ''
    return (
        f"CASE WHEN {p}provider IN ('stars','admin') THEN 0 "
        f"WHEN {p}net_rub>0 OR {p}cactus_fee_minor IS NOT NULL THEN {p}net_rub "
        f"WHEN {p}provider='cryptopay' THEN ROUND({p}amount_rub*(100.0-:crypto_fee)/100.0, 2) "
        f"WHEN {p}provider='merchant001' THEN ROUND({p}amount_rub*(100.0-:merchant001_fee)/100.0, 2) "
        f"ELSE ROUND({p}amount_rub*(100.0-:sbp_fee)/100.0, 2) END"
    )


async def owner_pnl_summary(db: Database, days: int | None) -> dict:
    rates = await revenue_rates(db)
    net_expr = net_revenue_sql()
    row = await db.read(f"""SELECT
        COALESCE(SUM(CASE WHEN partner_id IS NULL THEN {net_expr} ELSE 0 END), 0) AS own_net_rub,
        COALESCE(SUM(CASE WHEN partner_id IS NULL AND provider='stars' THEN amount_stars ELSE 0 END), 0) AS own_stars,
        COALESCE(SUM(CASE WHEN partner_id IS NOT NULL THEN {net_expr} ELSE 0 END), 0) AS partners_net_rub,
        COALESCE(SUM(CASE WHEN partner_id IS NOT NULL AND provider='stars' THEN amount_stars ELSE 0 END), 0) AS partners_stars,
        COALESCE(SUM(CASE WHEN partner_id IS NOT NULL THEN partner_rub ELSE 0 END), 0) AS partner_share_rub,
        COALESCE(SUM(CASE WHEN partner_id IS NOT NULL THEN partner_stars ELSE 0 END), 0) AS partner_share_stars,
        COUNT(CASE WHEN provider='cactuspay' AND cactus_fee_minor IS NULL AND partner_id IS NULL THEN 1 END)
            AS own_cactus_pending,
        COUNT(CASE WHEN provider='cactuspay' AND cactus_fee_minor IS NULL AND partner_id IS NOT NULL THEN 1 END)
            AS partner_cactus_pending
        FROM orders WHERE status='paid' AND provider!='admin' AND COALESCE(is_test, 0)=0 AND refund_requested_at IS NULL AND paid_at>=:cutoff""",
        {'cutoff': report_cutoff(days), **rates})
    timestamp = now()
    liabilities = await db.read("""WITH earnings AS (
        SELECT partner_id,SUM(CASE WHEN COALESCE(partner_available_at,paid_at,'')<=:now THEN partner_rub ELSE 0 END) AS rub,
            SUM(CASE WHEN COALESCE(partner_available_at,paid_at,'')>:now THEN partner_rub ELSE 0 END) AS hold_rub,
            SUM(CASE WHEN COALESCE(partner_available_at,paid_at,'')<=:now THEN partner_stars ELSE 0 END) AS stars,
            SUM(CASE WHEN COALESCE(partner_available_at,paid_at,'')>:now THEN partner_stars ELSE 0 END) AS hold
        FROM orders WHERE partner_id IS NOT NULL AND status='paid' AND refund_requested_at IS NULL
          AND provider!='admin' GROUP BY partner_id
    ), payouts AS (
        SELECT partner_id,SUM(amount_rub) AS rub,SUM(amount_stars) AS stars FROM partner_payouts GROUP BY partner_id
    )
    SELECT COALESCE(SUM(MAX(0,ROUND(COALESCE(e.rub,0)-COALESCE(p.rub,0),2))),0) AS due_rub,
        COALESCE(SUM(MAX(0,COALESCE(e.stars,0)-COALESCE(p.stars,0))),0) AS due_stars,
        COALESCE(SUM(MAX(0,ROUND(COALESCE(e.rub,0)+COALESCE(e.hold_rub,0)-COALESCE(p.rub,0),2))),0) AS debt_rub,
        COALESCE(SUM(MAX(0,COALESCE(e.stars,0)+COALESCE(e.hold,0)-COALESCE(p.stars,0))),0) AS debt_stars,
        COALESCE(SUM(e.hold),0) AS hold_stars, COALESCE(SUM(e.hold_rub),0) AS hold_rub,
        COALESCE(SUM(p.rub),0) AS paid_rub,COALESCE(SUM(p.stars),0) AS paid_stars
    FROM partners pr LEFT JOIN earnings e ON e.partner_id=pr.user_id
    LEFT JOIN payouts p ON p.partner_id=pr.user_id""", {'now': timestamp})
    own_net_rub = round(float(row['own_net_rub'] or 0), 2)
    own_stars = int(row['own_stars'] or 0)
    partners_net_rub = round(float(row['partners_net_rub'] or 0), 2)
    partners_stars = int(row['partners_stars'] or 0)
    partner_share_rub = round(float(row['partner_share_rub'] or 0), 2)
    partner_share_stars = int(row['partner_share_stars'] or 0)
    owner_from_partners_rub = round(partners_net_rub - partner_share_rub, 2)
    owner_from_partners_stars = partners_stars - partner_share_stars
    owner_total_rub = round(own_net_rub + owner_from_partners_rub, 2)
    owner_total_stars = own_stars + owner_from_partners_stars
    return {
        'own_net_rub': own_net_rub,
        'own_stars': own_stars,
        'partners_net_rub': partners_net_rub,
        'partners_stars': partners_stars,
        'partner_share_rub': partner_share_rub,
        'partner_share_stars': partner_share_stars,
        'owner_from_partners_rub': owner_from_partners_rub,
        'owner_from_partners_stars': owner_from_partners_stars,
        'owner_total_rub': owner_total_rub,
        'owner_total_stars': owner_total_stars,
        'cash_net_rub': round(own_net_rub + partners_net_rub, 2),
        'cash_stars': own_stars + partners_stars,
        'own_cactus_pending': row['own_cactus_pending'],
        'partner_cactus_pending': row['partner_cactus_pending'],
        'all_due_rub': round(float(liabilities['due_rub']), 2),
        'all_debt_rub': round(float(liabilities['debt_rub']), 2),
        'all_debt_stars': int(liabilities['debt_stars']),
        'all_hold_rub': round(float(liabilities['hold_rub']), 2),
        'all_due_stars': int(liabilities['due_stars']),
        'all_hold_stars': int(liabilities['hold_stars'] or 0),
        'all_paid_rub': round(float(liabilities['paid_rub'] or 0), 2),
        'all_paid_stars': int(liabilities['paid_stars'] or 0),
        'star_usd': rates['star_usd'],
        'usd_rub': rates['usd_rub'],
    }


async def partners_report(db: Database, days: int | None):
    cutoff = report_cutoff(days)
    req_cutoff = request_cutoff(days)
    timestamp = now()
    rates = await revenue_rates(db)
    net_expr = net_revenue_sql('o')
    return await db.read(f"""SELECT p.user_id, p.project_name, p.contact, p.share_pct, p.status,
        (SELECT COUNT(*) FROM welcome_channels c WHERE c.partner_id=p.user_id AND c.owner_type='partner') AS channels,
        (SELECT COUNT(DISTINCT e.user_id) FROM greeting_events e
         WHERE e.partner_id=p.user_id AND e.requested_at>=:req_cutoff) AS applicants,
        (SELECT COUNT(DISTINCT e.user_id) FROM greeting_events e
         WHERE e.partner_id=p.user_id AND e.requested_at>=:req_cutoff AND e.bot_started_at IS NOT NULL) AS started,
        COALESCE((SELECT COUNT(*) FROM orders o WHERE o.partner_id=p.user_id AND o.status='paid'
                  AND o.provider!='admin' AND o.refund_requested_at IS NULL AND o.paid_at>=:cutoff), 0) AS orders,
        COALESCE((SELECT COUNT(DISTINCT o.user_id) FROM orders o WHERE o.partner_id=p.user_id AND o.status='paid'
                  AND o.provider!='admin' AND o.refund_requested_at IS NULL AND o.paid_at>=:cutoff), 0) AS buyers,
        COALESCE((SELECT COUNT(*) FROM orders o WHERE o.partner_id=p.user_id AND o.status='refunded'
                  AND o.provider!='admin' AND COALESCE(o.paid_at, o.created_at)>=:cutoff), 0) AS refunded_orders,
        COALESCE((SELECT COUNT(*) FROM orders o WHERE o.partner_id=p.user_id AND o.status='paid'
                  AND o.provider='cactuspay' AND o.cactus_fee_minor IS NULL
                  AND o.refund_requested_at IS NULL AND o.paid_at>=:cutoff), 0) AS cactus_pending,
        COALESCE((SELECT SUM({net_expr}) FROM orders o WHERE o.partner_id=p.user_id AND o.status='paid'
                  AND o.provider!='admin' AND o.refund_requested_at IS NULL AND o.paid_at>=:cutoff), 0) AS net_rub,
        COALESCE((SELECT SUM(o.partner_rub) FROM orders o WHERE o.partner_id=p.user_id AND o.status='paid'
                  AND o.provider!='admin' AND o.refund_requested_at IS NULL AND o.paid_at>=:cutoff), 0) AS partner_rub,
        COALESCE((SELECT SUM(o.partner_stars) FROM orders o WHERE o.partner_id=p.user_id AND o.status='paid'
                  AND o.provider!='admin' AND o.refund_requested_at IS NULL AND o.paid_at>=:cutoff), 0) AS partner_stars,
        COALESCE((SELECT SUM(CASE WHEN o.provider='stars' THEN o.amount_stars ELSE 0 END) FROM orders o
                  WHERE o.partner_id=p.user_id AND o.status='paid' AND o.provider!='admin'
                    AND o.refund_requested_at IS NULL AND o.paid_at>=:cutoff), 0) AS gross_stars,
        COALESCE((SELECT SUM(o.partner_rub) FROM orders o WHERE o.partner_id=p.user_id AND o.status='paid'
                  AND o.provider!='admin' AND o.refund_requested_at IS NULL
                  AND COALESCE(o.partner_available_at, o.paid_at, '')<=:now), 0)
         - COALESCE((SELECT SUM(pp.amount_rub) FROM partner_payouts pp WHERE pp.partner_id=p.user_id), 0) AS due_rub,
        COALESCE((SELECT SUM(o.partner_rub) FROM orders o WHERE o.partner_id=p.user_id AND o.status='paid'
                  AND o.provider!='admin' AND o.refund_requested_at IS NULL
                  AND COALESCE(o.partner_available_at, o.paid_at, '')>:now), 0) AS hold_rub,
        COALESCE((SELECT SUM(o.partner_stars) FROM orders o WHERE o.partner_id=p.user_id AND o.status='paid'
                  AND o.provider!='admin' AND o.refund_requested_at IS NULL
                  AND COALESCE(o.partner_available_at, o.paid_at, '')<=:now), 0)
         - COALESCE((SELECT SUM(pp.amount_stars) FROM partner_payouts pp WHERE pp.partner_id=p.user_id), 0) AS due_stars,
        COALESCE((SELECT SUM(o.partner_stars) FROM orders o WHERE o.partner_id=p.user_id AND o.status='paid'
                  AND o.provider!='admin' AND o.refund_requested_at IS NULL
                  AND COALESCE(o.partner_available_at, o.paid_at, '')>:now), 0) AS hold_stars
        FROM partners p
        ORDER BY p.status='active' DESC, partner_rub DESC, p.created_at DESC""",
        {'cutoff': cutoff, 'req_cutoff': req_cutoff, 'now': timestamp, **rates}, many=True)


TRACKED_SCREENS = ('catalog', 'tariff', 'preview', 'checkout', 'stats', 'help', 'reviews', 'info')
JOURNEY_ONLY_SCREENS = ('home', 'profile', 'my_orders', 'accesses', 'access_card',
                        'support', 'agreement', 'privacy', 'partnership', 'promo_form', 'payment_support')
_GENERAL_SCREENS = ('catalog', 'stats', 'help', 'reviews', 'info')


def _user_source_sql(alias: str, source: str) -> str:
    base = f'AND {non_test_user_sql(alias)}'
    if source == 'owner':
        return f"{base} AND COALESCE({alias}.source_kind, '') != 'partner'"
    if source == 'partner':
        return f"{base} AND {alias}.source_kind = 'partner'"
    return base


def _order_source_sql(alias: str, source: str) -> str:
    base = f'AND COALESCE({alias}.is_test, 0)=0'
    if source == 'owner':
        return f'{base} AND {alias}.partner_id IS NULL'
    if source == 'partner':
        return f'{base} AND {alias}.partner_id IS NOT NULL'
    return base


def _base_users_cte(source: str) -> str:
    return f"""SELECT u.user_id FROM users u
    WHERE (u.first_start_at >= :cutoff OR (u.last_seen >= :cutoff AND u.last_seen != ''))
      {_user_source_sql('u', source)}
    UNION
    SELECT sv.user_id FROM screen_views sv
    LEFT JOIN users u ON u.user_id = sv.user_id
    WHERE sv.last_viewed_at >= :cutoff
      {_user_source_sql('u', source)}
    UNION
    SELECT o.user_id FROM orders o
    WHERE o.status = 'paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
      AND o.paid_at IS NOT NULL AND o.paid_at >= :cutoff
      {_order_source_sql('o', source)}"""


def _duration_metrics(deltas: list[int]) -> tuple[int, int | None, int | None]:
    if not deltas:
        return 0, None, None
    return len(deltas), int(round(statistics.median(deltas))), int(round(sum(deltas) / len(deltas)))


async def record_screen_view(db: Database, user_id: int | None, screen_key: str, tariff_id: int = 0, *,
                             order_id: str = '', provider: str = '', page: int = 0,
                             rub: int | None = None, stars: int | None = None,
                             journey_screen: str | None = None, journey_only: bool = False) -> bool:
    """Return whether a new observation was recorded, excluding retries and skipped views."""
    if not user_id or isinstance(user_id, bool) or user_id <= 0 or screen_key not in TRACKED_SCREENS + JOURNEY_ONLY_SCREENS or not hasattr(db, 'execute'):
        return False
    tid = int(tariff_id or 0)
    if tid < 0:
        return False
    timestamp = now()
    layout = storefront_layout_for(user_id) or POST_LAYOUT
    sql = """INSERT INTO screen_views(user_id, screen_key, tariff_id, first_viewed_at, last_viewed_at, views_count)
             VALUES(?, ?, ?, ?, ?, 1)
             ON CONFLICT(user_id, screen_key, tariff_id) DO UPDATE SET
                 last_viewed_at = MAX(screen_views.last_viewed_at, excluded.last_viewed_at),
                 views_count = views_count + 1"""
    params = (int(user_id), screen_key, tid, timestamp, timestamp)
    storefront = screen_key in ('catalog', 'tariff', 'preview', 'checkout')
    experiment_id = storefront_experiment_for(user_id) if storefront else None

    from .journey import insert_event, stamp, tracking_enabled, interaction_ref
    if not tracking_enabled.get():
        return False
    observed_at = stamp()
    ref = interaction_ref.get()
    dedup = f'view:{user_id}:{ref}:{screen_key}:{tid}:{page}:{journey_screen or ""}' if ref else None

    def txn(con):
        # Telegram can retry a delivered update. Do not inflate either report.
        if dedup and con.execute('SELECT 1 FROM journey_events WHERE dedup_key=?',(dedup,)).fetchone():
            return False
        if journey_only or screen_key in JOURNEY_ONLY_SCREENS:
            insert_event(con, user_id, 'view', screen_key, tariff_id=tid, order_id=order_id,
                         provider=provider, page=page, layout=layout, rub=rub, stars=stars,
                         occurred_at=observed_at, dedup=dedup)
            return True
        con.execute(sql, params)
        attribution = latest_greeting_touch(con, user_id) if screen_key == 'tariff' else None
        view = con.execute('''INSERT INTO storefront_events(user_id,screen_key,tariff_id,viewed_at,greeting_event_id)
            VALUES(?,?,?,?,?)''', (user_id, screen_key, tid, timestamp, attribution['id'] if attribution else None))
        insert_event(con, user_id, 'view', journey_screen or screen_key, tariff_id=tid, order_id=order_id,
                     provider=provider, page=page, layout=layout, rub=rub, stars=stars,
                     occurred_at=observed_at, view_id=view.lastrowid, dedup=dedup)
        if not storefront:
            return True
        if experiment_id is not None:
            exposure_con(con, experiment_id, user_id, timestamp)
        con.execute(
            """INSERT INTO storefront_views(storefront_layout, user_id, last_viewed_at, last_checkout_at)
               VALUES(?, ?, ?, ?)
               ON CONFLICT(storefront_layout, user_id) DO UPDATE SET
                 last_viewed_at=MAX(storefront_views.last_viewed_at, excluded.last_viewed_at),
                 last_checkout_at=CASE WHEN excluded.last_checkout_at IS NULL THEN storefront_views.last_checkout_at
                     ELSE MAX(COALESCE(storefront_views.last_checkout_at, ''), excluded.last_checkout_at) END""",
            (layout, int(user_id), timestamp, timestamp if screen_key == 'checkout' else None),
        )
        return True

    return await db.atomic(txn)


async def record_invoice_failure(db: Database, order_id: str, kind: str) -> None:
    timestamp = now()
    await db.execute('''UPDATE orders SET invoice_failure_at=?,invoice_failure_kind=?,
        invoice_rejected_at=CASE WHEN ?='rejected' THEN ? ELSE invoice_rejected_at END
        WHERE id=? AND payment_url='' AND external_id='' AND status IN ('pending','expired','failed')''',
                     (timestamp, kind, kind, timestamp, order_id))


async def record_invoice_shown(db: Database, order_id: str) -> None:
    timestamp = now()
    await db.execute('''UPDATE orders SET invoice_shown_at=COALESCE(invoice_shown_at,?),
        checkout_shown_at=CASE WHEN provider='stars' AND status='pending' THEN ? ELSE checkout_shown_at END
        WHERE id=?''', (timestamp, timestamp, order_id))


async def storefront_conversion_summary(db: Database, days: int | None, *, source: str = 'all') -> dict:
    rows = await db.read(f"""WITH visits AS (
            SELECT v.storefront_layout, v.user_id, v.last_checkout_at>=:cutoff AS saw_checkout
            FROM storefront_views v LEFT JOIN users u ON u.user_id=v.user_id
            WHERE v.last_viewed_at>=:cutoff {_user_source_sql('u', source)}
        ), paid AS (
            SELECT o.storefront_layout, o.user_id, COUNT(*) AS orders
            FROM orders o
            WHERE o.status='paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
              AND o.paid_at>=:cutoff {_order_source_sql('o', source)}
            GROUP BY o.storefront_layout, o.user_id
        ), audience AS (
            SELECT storefront_layout, user_id FROM visits
            UNION
            SELECT storefront_layout, user_id FROM paid
        )
        SELECT a.storefront_layout, COUNT(v.user_id) AS visitors,
               COUNT(CASE WHEN v.saw_checkout THEN 1 END) AS checkout_users,
               COUNT(p.user_id) AS buyers, COALESCE(SUM(p.orders), 0) AS paid_orders,
               COUNT(CASE WHEN v.user_id IS NOT NULL AND p.user_id IS NOT NULL THEN 1 END) AS visitor_buyers,
               COUNT(CASE WHEN v.saw_checkout AND p.user_id IS NOT NULL THEN 1 END) AS checkout_buyers
        FROM audience a
        LEFT JOIN visits v USING(storefront_layout, user_id)
        LEFT JOIN paid p USING(storefront_layout, user_id)
        GROUP BY a.storefront_layout""", {'cutoff': report_cutoff(days)}, many=True)
    by_layout = {row['storefront_layout']: row for row in rows}
    return {layout: by_layout.get(layout, dict.fromkeys(
        ('visitors', 'checkout_users', 'buyers', 'paid_orders', 'visitor_buyers', 'checkout_buyers'), 0,
    )) for layout in LAYOUT_LABELS}


async def screen_views_summary(db: Database, days: int | None, *, source: str = 'all') -> dict:
    """Return period audience, storefront micro-funnel, and unique reach per general screen."""
    cutoff = report_cutoff(days)
    hits_sql = ('SELECT screen_key, SUM(views_count) AS n FROM period_views GROUP BY screen_key' if days is None else
                f'''SELECT v.screen_key, COUNT(*) AS n FROM storefront_events v LEFT JOIN users u ON u.user_id=v.user_id
                    WHERE v.viewed_at>=:cutoff {_user_source_sql('u', source)} GROUP BY v.screen_key''')
    row = await db.read(
        f"""WITH base_users AS ({_base_users_cte(source)}),
        period_views AS (
            SELECT sv.screen_key, sv.user_id, sv.views_count
            FROM screen_views sv
            LEFT JOIN users u ON u.user_id = sv.user_id
            WHERE sv.last_viewed_at >= :cutoff
              {_user_source_sql('u', source)}
        ), period_hits AS ({hits_sql})
        SELECT
            (SELECT COUNT(*) FROM base_users) AS base_users,
            (SELECT COUNT(DISTINCT o.user_id) FROM orders o
             WHERE o.status = 'paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
               AND o.paid_at IS NOT NULL AND o.paid_at >= :cutoff
               {_order_source_sql('o', source)}) AS buyers,
            COUNT(DISTINCT CASE WHEN screen_key = 'catalog' THEN user_id END) AS catalog_users,
            COALESCE((SELECT n FROM period_hits WHERE screen_key='catalog'),0) AS catalog_views,
            COUNT(DISTINCT CASE WHEN screen_key = 'tariff' THEN user_id END) AS any_tariff_users,
            COUNT(DISTINCT CASE WHEN screen_key = 'preview' THEN user_id END) AS any_preview_users,
            COUNT(DISTINCT CASE WHEN screen_key = 'checkout' THEN user_id END) AS any_checkout_users,
            COUNT(DISTINCT CASE WHEN screen_key = 'stats' THEN user_id END) AS stats_users,
            COALESCE((SELECT n FROM period_hits WHERE screen_key='stats'),0) AS stats_views,
            COUNT(DISTINCT CASE WHEN screen_key = 'help' THEN user_id END) AS help_users,
            COALESCE((SELECT n FROM period_hits WHERE screen_key='help'),0) AS help_views,
            COUNT(DISTINCT CASE WHEN screen_key = 'reviews' THEN user_id END) AS reviews_users,
            COALESCE((SELECT n FROM period_hits WHERE screen_key='reviews'),0) AS reviews_views,
            COUNT(DISTINCT CASE WHEN screen_key = 'info' THEN user_id END) AS info_users,
            COALESCE((SELECT n FROM period_hits WHERE screen_key='info'),0) AS info_views
        FROM period_views""",
        {'cutoff': cutoff},
    ) or {}
    base_users = int(row.get('base_users') or 0)
    return {
        'base_users': base_users,
        'micro_funnel': {
            'base': base_users,
            'catalog': int(row.get('catalog_users') or 0),
            'any_tariff': int(row.get('any_tariff_users') or 0),
            'any_preview': int(row.get('any_preview_users') or 0),
            'any_checkout': int(row.get('any_checkout_users') or 0),
            'buyers': int(row.get('buyers') or 0),
        },
        'screens': {
            key: {
                'users': int(row.get(f'{key}_users') or 0),
                'views': int(row.get(f'{key}_views') or 0),
            }
            for key in _GENERAL_SCREENS
        },
    }


async def _tariff_views_rows(db: Database, days: int | None, *, source: str = 'all',
                             include_tariff_id: int | None = None) -> list[dict]:
    from .ui import has_tariff_preview

    cutoff = report_cutoff(days)
    tariffs_list = await db.read(
        'SELECT id, title, active, micro_offer, description, preview_description, '
        'media_id, media_type, preview_media_id, preview_media_type FROM tariffs',
        many=True,
    )
    tariffs_by_id = {int(t['id']): t for t in tariffs_list}

    sv_rows = await db.read(
        f"""WITH period_paid AS (
            SELECT o.user_id, o.tariff_id
            FROM orders o
            WHERE o.status = 'paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
              AND o.paid_at IS NOT NULL AND o.paid_at >= :cutoff AND o.tariff_id IS NOT NULL
              {_order_source_sql('o', source)}
        ),
        period_buyers AS (
            SELECT DISTINCT tariff_id, user_id FROM period_paid
        ),
        period_sv AS (
            SELECT sv.tariff_id, sv.user_id,
                   MAX(CASE WHEN sv.screen_key = 'tariff' THEN 1 ELSE 0 END) AS has_tariff,
                   MAX(CASE WHEN sv.screen_key = 'tariff' THEN sv.views_count ELSE 0 END) AS tariff_views,
                   MAX(CASE WHEN sv.screen_key = 'preview' THEN 1 ELSE 0 END) AS has_preview,
                   MAX(CASE WHEN sv.screen_key = 'preview' THEN sv.views_count ELSE 0 END) AS preview_views,
                   MAX(CASE WHEN sv.screen_key = 'checkout' THEN 1 ELSE 0 END) AS has_checkout
            FROM screen_views sv
            LEFT JOIN users u ON u.user_id = sv.user_id
            WHERE sv.screen_key IN ('tariff', 'preview', 'checkout')
              AND sv.tariff_id > 0
              AND sv.last_viewed_at >= :cutoff
              {_user_source_sql('u', source)}
            GROUP BY sv.tariff_id, sv.user_id
        )
        SELECT sv.tariff_id,
               SUM(sv.has_tariff) AS viewers,
               SUM(sv.tariff_views) AS total_views,
               SUM(CASE WHEN sv.has_tariff = 1 AND sv.tariff_views >= 2 THEN 1 ELSE 0 END) AS repeat_viewers,
               SUM(sv.has_preview) AS preview_users,
               SUM(sv.preview_views) AS preview_total_views,
               SUM(CASE WHEN sv.has_preview = 1 AND sv.preview_views >= 2 THEN 1 ELSE 0 END) AS preview_repeat_users,
               SUM(CASE WHEN sv.has_tariff = 1 OR sv.has_preview = 1 THEN 1 ELSE 0 END) AS preview_base,
               SUM(CASE WHEN sv.has_preview = 1 AND sv.has_checkout = 1 THEN 1 ELSE 0 END) AS preview_checkout_users,
               SUM(CASE WHEN sv.has_preview = 1 AND pb.user_id IS NOT NULL THEN 1 ELSE 0 END) AS preview_buyers,
               SUM(sv.has_checkout) AS checkout_users,
               COUNT(*) AS checkout_base,
               SUM(CASE WHEN sv.has_tariff = 1 AND pb.user_id IS NOT NULL THEN 1 ELSE 0 END) AS viewed_buyers,
               SUM(CASE WHEN sv.has_checkout = 1 AND pb.user_id IS NOT NULL THEN 1 ELSE 0 END) AS checkout_buyers,
               SUM(CASE WHEN sv.has_tariff = 1 AND sv.has_preview = 1 THEN 1 ELSE 0 END) AS lift_with_users,
               SUM(CASE WHEN sv.has_tariff = 1 AND sv.has_preview = 1 AND pb.user_id IS NOT NULL THEN 1 ELSE 0 END) AS lift_with_buyers
        FROM period_sv sv
        LEFT JOIN period_buyers pb ON pb.tariff_id = sv.tariff_id AND pb.user_id = sv.user_id
        GROUP BY sv.tariff_id""",
        {'cutoff': cutoff},
        many=True,
    )
    sv_by_id = {int(r['tariff_id']): r for r in sv_rows}

    sales_rows = await db.read(
        f"""SELECT o.tariff_id,
                   COUNT(*) AS sales,
                   COUNT(DISTINCT o.user_id) AS buyers,
                   COALESCE(SUM(CASE WHEN o.provider != 'stars' THEN o.amount_rub ELSE 0 END), 0) AS rub,
                   COALESCE(SUM(CASE WHEN o.provider = 'stars' THEN o.amount_stars ELSE 0 END), 0) AS stars,
                   (SELECT o2.title FROM orders o2
                    WHERE o2.tariff_id = o.tariff_id AND o2.status = 'paid' AND {commercial_order_sql('o2')}
                      AND o2.refund_requested_at IS NULL AND o2.paid_at IS NOT NULL AND o2.paid_at >= :cutoff
                      {_order_source_sql('o2', source)}
                    ORDER BY o2.paid_at DESC, o2.created_at DESC, o2.rowid DESC LIMIT 1) AS latest_title
        FROM orders o
        WHERE o.status = 'paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
          AND o.paid_at IS NOT NULL AND o.paid_at >= :cutoff AND o.tariff_id IS NOT NULL
          {_order_source_sql('o', source)}
        GROUP BY o.tariff_id""",
        {'cutoff': cutoff},
        many=True,
    )
    sales_by_id = {int(r['tariff_id']): r for r in sales_rows}

    first_rows = await db.read(
        f"""WITH first_tariff_orders AS (
            SELECT o.user_id, o.tariff_id, o.paid_at, o.partner_id, o.is_test,
                   ROW_NUMBER() OVER (
                       PARTITION BY o.user_id, o.tariff_id
                       ORDER BY o.paid_at, o.created_at, o.rowid
                   ) AS rn
            FROM orders o
            WHERE o.status = 'paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
              AND o.paid_at IS NOT NULL AND o.tariff_id IS NOT NULL
        )
        SELECT f.tariff_id, f.paid_at, sv.first_viewed_at, u.first_start_at
        FROM first_tariff_orders f
        LEFT JOIN screen_views sv
          ON sv.user_id = f.user_id AND sv.screen_key = 'tariff' AND sv.tariff_id = f.tariff_id
        LEFT JOIN users u ON u.user_id = f.user_id
        WHERE f.rn = 1 AND f.paid_at >= :cutoff
          {_order_source_sql('f', source)}""",
        {'cutoff': cutoff},
        many=True,
    )
    card_deltas: dict[int, list[int]] = {}
    start_deltas: dict[int, list[int]] = {}
    for row in first_rows:
        tid = int(row['tariff_id'])
        paid_ts = iso_unix(row['paid_at'])
        if paid_ts is None:
            continue
        if row['first_viewed_at']:
            view_ts = iso_unix(row['first_viewed_at'])
            if view_ts is not None and view_ts <= paid_ts:
                card_deltas.setdefault(tid, []).append(paid_ts - view_ts)
        if row['first_start_at']:
            start_ts = iso_unix(row['first_start_at'])
            if start_ts is not None and start_ts <= paid_ts:
                start_deltas.setdefault(tid, []).append(paid_ts - start_ts)

    included_ids = {tid for tid, t in tariffs_by_id.items() if t['active']} | set(sv_by_id) | set(sales_by_id)
    if include_tariff_id is not None and include_tariff_id in tariffs_by_id:
        included_ids.add(include_tariff_id)

    missing_title_ids = [
        tid for tid in included_ids
        if tid not in tariffs_by_id and not (sales_by_id.get(tid) or {}).get('latest_title')
    ]
    fallback_titles: dict[int, str] = {}
    if missing_title_ids:
        placeholders = ','.join('?' for _ in missing_title_ids)
        for o_row in await db.read(
            f"""SELECT tariff_id, title FROM orders
                WHERE tariff_id IN ({placeholders})
                ORDER BY paid_at DESC, created_at DESC, rowid DESC""",
            tuple(missing_title_ids),
            many=True,
        ):
            fallback_titles.setdefault(int(o_row['tariff_id']), o_row['title'])

    results: list[dict] = []
    for tid in included_ids:
        t = tariffs_by_id.get(tid)
        sv = sv_by_id.get(tid, {})
        sale = sales_by_id.get(tid, {})
        title = (t['title'] if t else None) or sale.get('latest_title') or fallback_titles.get(tid) or f'Товар #{tid}'
        viewers = int(sv.get('viewers') or 0)
        viewed_buyers = int(sv.get('viewed_buyers') or 0)
        preview_users = int(sv.get('preview_users') or 0)
        preview_total_views = int(sv.get('preview_total_views') or 0)
        with_users = int(sv.get('lift_with_users') or 0)
        with_buyers = int(sv.get('lift_with_buyers') or 0)
        rub = int(sale.get('rub') or 0)
        stars = int(sale.get('stars') or 0)
        deltas = card_deltas.get(tid, [])
        time_samples, median_buy_sec, avg_buy_sec = _duration_metrics(deltas)
        start_time_samples, start_median_sec, start_avg_sec = _duration_metrics(start_deltas.get(tid, []))
        results.append({
            'tariff_id': tid,
            'title': title,
            'active': bool(t['active']) if t else False,
            'micro_offer': bool(t['micro_offer']) if t else False,
            'has_preview_section': has_tariff_preview(t) if t else False,
            'viewers': viewers,
            'total_views': int(sv.get('total_views') or 0),
            'repeat_viewers': int(sv.get('repeat_viewers') or 0),
            'preview_users': preview_users,
            'preview_total_views': preview_total_views,
            'preview_repeat_users': int(sv.get('preview_repeat_users') or 0),
            'preview_avg_views': round(preview_total_views / preview_users, 2) if preview_users > 0 else 0.0,
            'preview_base': int(sv.get('preview_base') or 0),
            'preview_checkout_users': int(sv.get('preview_checkout_users') or 0),
            'preview_buyers': int(sv.get('preview_buyers') or 0),
            'checkout_users': int(sv.get('checkout_users') or 0),
            'checkout_base': int(sv.get('checkout_base') or 0),
            'buyers': int(sale.get('buyers') or 0),
            'sales': int(sale.get('sales') or 0),
            'rub': rub,
            'stars': stars,
            'viewed_buyers': viewed_buyers,
            'checkout_buyers': int(sv.get('checkout_buyers') or 0),
            'rpv_rub': round(rub / viewers, 1) if viewers > 0 else 0.0,
            'rpv_stars': round(stars / viewers, 1) if viewers > 0 else 0.0,
            'time_samples': time_samples,
            'median_buy_sec': median_buy_sec,
            'avg_buy_sec': avg_buy_sec,
            'fast_15m': sum(1 for d in deltas if d <= 900),
            'mid_3h': sum(1 for d in deltas if 900 < d <= 10800),
            'slow_3h': sum(1 for d in deltas if d > 10800),
            'start_time_samples': start_time_samples,
            'start_median_sec': start_median_sec,
            'start_avg_sec': start_avg_sec,
            'preview_lift': {
                'with_users': with_users,
                'with_buyers': with_buyers,
                'without_users': viewers - with_users,
                'without_buyers': viewed_buyers - with_buyers,
            },
        })
    results.sort(key=lambda r: (-r['viewers'], -r['buyers'], -r['sales'], r['title'], r['tariff_id']))
    return results


async def tariff_views_report(db: Database, days: int | None, *, source: str = 'all') -> list[dict]:
    """Return per-tariff screen views, cohort conversions, RPV, and purchase speed metrics."""
    return await _tariff_views_rows(db, days, source=source)


async def tariff_preview_views_report(db: Database, days: int | None, *, source: str = 'all') -> list[dict]:
    """Return per-tariff 'What's inside?' view metrics ordered by preview reach."""
    rows = await _tariff_views_rows(db, days, source=source)
    rows.sort(key=lambda r: (
        -r['preview_users'],
        -r['preview_buyers'],
        -r['viewers'],
        -int(r['has_preview_section']),
        r['title'],
        r['tariff_id'],
    ))
    return rows


async def tariff_deep_dive(db: Database, tariff_id: int, days: int | None, *, source: str = 'all') -> dict | None:
    """Return detailed funnel, speed, preview lift, and cross-purchase data for one tariff."""
    rows = await _tariff_views_rows(db, days, source=source, include_tariff_id=tariff_id)
    row = next((item for item in rows if item['tariff_id'] == tariff_id), None)
    if row is None:
        return None
    cutoff = report_cutoff(days)
    base_row = await db.read(
        f'WITH base_users AS ({_base_users_cte(source)}) SELECT COUNT(*) AS n FROM base_users',
        {'cutoff': cutoff},
    ) or {}
    base_users = int(base_row.get('n') or 0)
    also_rows = await db.read(
        f"""WITH viewers AS (
            SELECT DISTINCT sv.user_id
            FROM screen_views sv
            LEFT JOIN users u ON u.user_id = sv.user_id
            WHERE sv.screen_key = 'tariff' AND sv.tariff_id = :tid
              AND sv.last_viewed_at >= :cutoff
              {_user_source_sql('u', source)}
        )
        SELECT o.tariff_id,
               COALESCE(t.title, MAX(o.title), 'Товар #' || o.tariff_id) AS title,
               COUNT(DISTINCT o.user_id) AS buyers
        FROM orders o
        JOIN viewers v ON v.user_id = o.user_id
        LEFT JOIN tariffs t ON t.id = o.tariff_id
        WHERE o.status = 'paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
          AND o.paid_at IS NOT NULL AND o.paid_at >= :cutoff
          AND o.tariff_id IS NOT NULL AND o.tariff_id != :tid
          {_order_source_sql('o', source)}
        GROUP BY o.tariff_id
        ORDER BY buyers DESC, title ASC, o.tariff_id ASC
        LIMIT 4""",
        {'cutoff': cutoff, 'tid': tariff_id},
        many=True,
    )
    viewers = row['viewers']
    return {
        **row,
        'base_users': base_users,
        'avg_views_per_user': round(row['total_views'] / viewers, 2) if viewers > 0 else 0.0,
        'also_bought': [
            {'tariff_id': int(r['tariff_id']), 'title': r['title'], 'buyers': int(r['buyers'] or 0)}
            for r in also_rows
        ],
    }


async def behavior_insights_report(db: Database, days: int | None, *, source: str = 'all') -> dict:
    """Return view-to-purchase transitions, repeat upgrade paths, screen CR lifts, and Premium split."""
    cutoff = report_cutoff(days)
    transition_rows = await db.read(
        f"""WITH numbered AS ({_PAYMENT_NUMBERS}),
        first_buyers AS (
            SELECT n.user_id, n.tariff_id AS to_tariff_id, n.title AS to_order_title, n.paid_at
            FROM numbered n
            WHERE n.payment_number = 1
              AND n.status = 'paid' AND n.refund_requested_at IS NULL
              AND n.tariff_id IS NOT NULL AND n.paid_at >= :cutoff
              {_order_source_sql('n', source)}
        ),
        ranked_views AS (
            SELECT fb.user_id, fb.to_tariff_id, fb.to_order_title,
                   sv.tariff_id AS from_tariff_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY fb.user_id
                       ORDER BY datetime(sv.first_viewed_at) ASC, sv.first_viewed_at ASC, sv.tariff_id ASC
                   ) AS rn
            FROM first_buyers fb
            JOIN screen_views sv
              ON sv.user_id = fb.user_id AND sv.screen_key = 'tariff' AND sv.tariff_id > 0
            WHERE datetime(sv.first_viewed_at) <= datetime(fb.paid_at)
        )
        SELECT rv.from_tariff_id,
               COALESCE(tf.title, (
                   SELECT o3.title FROM orders o3 WHERE o3.tariff_id = rv.from_tariff_id
                   ORDER BY o3.paid_at DESC, o3.created_at DESC, o3.rowid DESC LIMIT 1
               ), 'Товар #' || rv.from_tariff_id) AS from_title,
               rv.to_tariff_id,
               COALESCE(tt.title, MAX(rv.to_order_title), 'Товар #' || rv.to_tariff_id) AS to_title,
               COUNT(*) AS buyers
        FROM ranked_views rv
        LEFT JOIN tariffs tf ON tf.id = rv.from_tariff_id
        LEFT JOIN tariffs tt ON tt.id = rv.to_tariff_id
        WHERE rv.rn = 1
        GROUP BY rv.from_tariff_id, rv.to_tariff_id""",
        {'cutoff': cutoff},
        many=True,
    )
    from_totals: dict[int, int] = {}
    for row in transition_rows:
        fid = int(row['from_tariff_id'])
        from_totals[fid] = from_totals.get(fid, 0) + int(row['buyers'] or 0)
    transitions = [
        {
            'from_tariff_id': int(row['from_tariff_id']),
            'from_title': row['from_title'],
            'to_tariff_id': int(row['to_tariff_id']),
            'to_title': row['to_title'],
            'buyers': int(row['buyers'] or 0),
            'from_total': from_totals[int(row['from_tariff_id'])],
            'is_cross': int(row['from_tariff_id']) != int(row['to_tariff_id']),
        }
        for row in transition_rows
    ]
    transitions.sort(key=lambda r: (-r['buyers'], -int(r['is_cross']), r['from_tariff_id'], r['to_tariff_id']))
    transitions = transitions[:8]

    upgrade_rows = await db.read(
        f"""WITH numbered AS ({_PAYMENT_NUMBERS})
        SELECT f.tariff_id AS first_tariff_id,
               COALESCE(tf.title, MAX(f.title), 'Товар #' || f.tariff_id) AS first_title,
               n.tariff_id AS next_tariff_id,
               COALESCE(tn.title, MAX(n.title), 'Товар #' || n.tariff_id) AS next_title,
               COUNT(DISTINCT n.user_id) AS buyers
        FROM numbered n
        JOIN numbered f ON f.user_id = n.user_id AND f.payment_number = 1
        LEFT JOIN tariffs tf ON tf.id = f.tariff_id
        LEFT JOIN tariffs tn ON tn.id = n.tariff_id
        WHERE f.status = 'paid' AND f.refund_requested_at IS NULL AND f.tariff_id IS NOT NULL
          AND n.payment_number >= 2
          AND n.status = 'paid' AND n.refund_requested_at IS NULL AND n.tariff_id IS NOT NULL
          AND n.paid_at >= :cutoff
          {_order_source_sql('n', source)}
        GROUP BY f.tariff_id, n.tariff_id
        ORDER BY buyers DESC, first_tariff_id ASC, next_tariff_id ASC
        LIMIT 5""",
        {'cutoff': cutoff},
        many=True,
    )
    upgrade_paths = [
        {
            'first_tariff_id': int(r['first_tariff_id']),
            'first_title': r['first_title'],
            'next_tariff_id': int(r['next_tariff_id']),
            'next_title': r['next_title'],
            'buyers': int(r['buyers'] or 0),
        }
        for r in upgrade_rows
    ]

    lift_row = await db.read(
        f"""WITH cohort AS (
            SELECT DISTINCT sv.user_id
            FROM screen_views sv
            LEFT JOIN users u ON u.user_id = sv.user_id
            WHERE sv.screen_key = 'tariff' AND sv.last_viewed_at >= :cutoff
              {_user_source_sql('u', source)}
        ),
        paid_users AS (
            SELECT DISTINCT o.user_id
            FROM orders o
            WHERE o.status = 'paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
              AND o.paid_at IS NOT NULL AND o.paid_at >= :cutoff
              {_order_source_sql('o', source)}
        ),
        user_flags AS (
            SELECT c.user_id,
                   CASE WHEN p.user_id IS NOT NULL THEN 1 ELSE 0 END AS is_paid,
                   MAX(CASE WHEN sv.screen_key = 'preview' THEN 1 ELSE 0 END) AS has_preview,
                   MAX(CASE WHEN sv.screen_key = 'reviews' THEN 1 ELSE 0 END) AS has_reviews,
                   MAX(CASE WHEN sv.screen_key = 'stats' THEN 1 ELSE 0 END) AS has_stats,
                   MAX(CASE WHEN sv.screen_key = 'info' THEN 1 ELSE 0 END) AS has_info,
                   MAX(CASE WHEN sv.screen_key = 'help' THEN 1 ELSE 0 END) AS has_help
            FROM cohort c
            LEFT JOIN paid_users p ON p.user_id = c.user_id
            LEFT JOIN screen_views sv
              ON sv.user_id = c.user_id
             AND sv.screen_key IN ('preview', 'reviews', 'stats', 'info', 'help')
             AND sv.last_viewed_at >= :cutoff
            GROUP BY c.user_id, is_paid
        )
        SELECT COUNT(*) AS cohort_size,
               COALESCE(SUM(is_paid), 0) AS cohort_paid,
               COALESCE(SUM(has_preview), 0) AS preview_users,
               COALESCE(SUM(CASE WHEN has_preview = 1 AND is_paid = 1 THEN 1 ELSE 0 END), 0) AS preview_buyers,
               COALESCE(SUM(has_reviews), 0) AS reviews_users,
               COALESCE(SUM(CASE WHEN has_reviews = 1 AND is_paid = 1 THEN 1 ELSE 0 END), 0) AS reviews_buyers,
               COALESCE(SUM(has_stats), 0) AS stats_users,
               COALESCE(SUM(CASE WHEN has_stats = 1 AND is_paid = 1 THEN 1 ELSE 0 END), 0) AS stats_buyers,
               COALESCE(SUM(has_info), 0) AS info_users,
               COALESCE(SUM(CASE WHEN has_info = 1 AND is_paid = 1 THEN 1 ELSE 0 END), 0) AS info_buyers,
               COALESCE(SUM(has_help), 0) AS help_users,
               COALESCE(SUM(CASE WHEN has_help = 1 AND is_paid = 1 THEN 1 ELSE 0 END), 0) AS help_buyers
        FROM user_flags""",
        {'cutoff': cutoff},
    ) or {}
    cohort_size = int(lift_row.get('cohort_size') or 0)
    cohort_paid = int(lift_row.get('cohort_paid') or 0)
    screen_cr_lift = {}
    for key in ('preview', 'reviews', 'stats', 'info', 'help'):
        vu = int(lift_row.get(f'{key}_users') or 0)
        vb = int(lift_row.get(f'{key}_buyers') or 0)
        screen_cr_lift[key] = {
            'viewed_users': vu,
            'viewed_buyers': vb,
            'not_viewed_users': cohort_size - vu,
            'not_viewed_buyers': cohort_paid - vb,
        }

    seg_rows = await db.read(
        f"""WITH base_users AS ({_base_users_cte(source)}),
        tariff_viewers AS (
            SELECT DISTINCT sv.user_id
            FROM screen_views sv
            LEFT JOIN users u ON u.user_id = sv.user_id
            WHERE sv.screen_key = 'tariff' AND sv.last_viewed_at >= :cutoff
              {_user_source_sql('u', source)}
        ),
        paid_users AS (
            SELECT DISTINCT o.user_id
            FROM orders o
            WHERE o.status = 'paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
              AND o.paid_at IS NOT NULL AND o.paid_at >= :cutoff
              {_order_source_sql('o', source)}
        )
        SELECT CASE WHEN COALESCE(u.is_premium, 0) != 0 THEN 'premium' ELSE 'regular' END AS seg,
               COUNT(*) AS users,
               SUM(CASE WHEN {is_blocked_sql('u')} THEN 1 ELSE 0 END) AS blocked,
               SUM(CASE WHEN tv.user_id IS NOT NULL THEN 1 ELSE 0 END) AS tariff_viewers,
               SUM(CASE WHEN pu.user_id IS NOT NULL THEN 1 ELSE 0 END) AS buyers
        FROM base_users b
        LEFT JOIN users u ON u.user_id = b.user_id
        LEFT JOIN tariff_viewers tv ON tv.user_id = b.user_id
        LEFT JOIN paid_users pu ON pu.user_id = b.user_id
        GROUP BY seg""",
        {'cutoff': cutoff},
        many=True,
    )
    top_rows = await db.read(
        f"""SELECT CASE WHEN COALESCE(u.is_premium, 0) != 0 THEN 'premium' ELSE 'regular' END AS seg,
                   sv.tariff_id,
                   COALESCE(t.title, 'Товар #' || sv.tariff_id) AS title,
                   COUNT(DISTINCT sv.user_id) AS viewers
        FROM screen_views sv
        LEFT JOIN users u ON u.user_id = sv.user_id
        LEFT JOIN tariffs t ON t.id = sv.tariff_id
        WHERE sv.screen_key = 'tariff' AND sv.tariff_id > 0 AND sv.last_viewed_at >= :cutoff
          {_user_source_sql('u', source)}
        GROUP BY seg, sv.tariff_id
        ORDER BY viewers DESC, title ASC, sv.tariff_id ASC""",
        {'cutoff': cutoff},
        many=True,
    )
    seg_map = {r['seg']: r for r in seg_rows}
    top_map: dict[str, dict] = {}
    for r in top_rows:
        top_map.setdefault(r['seg'], r)
    premium_split = {}
    for seg in ('premium', 'regular'):
        sr = seg_map.get(seg, {})
        tr = top_map.get(seg)
        premium_split[seg] = {
            'users': int(sr.get('users') or 0),
            'blocked': int(sr.get('blocked') or 0),
            'tariff_viewers': int(sr.get('tariff_viewers') or 0),
            'buyers': int(sr.get('buyers') or 0),
            'top_tariff_title': tr['title'] if tr else None,
            'top_tariff_viewers': int(tr['viewers']) if tr else 0,
        }

    return {
        'transitions': transitions,
        'upgrade_paths': upgrade_paths,
        'screen_cr_lift': screen_cr_lift,
        'premium_split': premium_split,
    }


async def payment_methods_funnel(db: Database, days: int | None, *, source: str = 'all') -> dict:
    """Return order-created cohort funnel and drop-off per payment provider."""
    cutoff = report_cutoff(days)
    period_orders_cte = f"""period_orders AS (
        SELECT o.user_id, o.provider, o.status, o.amount_rub, o.amount_stars,
               o.checkout_shown_at, o.invoice_shown_at, o.invoice_sent_at, o.invoice_sending_at,
               o.payment_url, o.external_id, o.checkout_id, o.paid_at, o.refund_requested_at,
               o.invoice_failure_at, o.invoice_rejected_at
        FROM orders o
        WHERE o.created_at >= :cutoff AND {commercial_order_sql('o')}
          {_order_source_sql('o', source)}
    )"""
    summary = await db.read(
        f"""WITH {period_orders_cte},
        checkout_users AS (
            SELECT sv.user_id
            FROM screen_views sv
            LEFT JOIN users u ON u.user_id = sv.user_id
            WHERE sv.screen_key = 'checkout' AND sv.last_viewed_at >= :cutoff
              {_user_source_sql('u', source)}
            UNION
            SELECT po.user_id
            FROM period_orders po
            WHERE po.checkout_shown_at IS NOT NULL OR po.invoice_sent_at IS NOT NULL
               OR po.invoice_sending_at IS NOT NULL OR po.payment_url != ''
               OR po.external_id != '' OR po.checkout_id != ''
               OR po.paid_at IS NOT NULL OR po.status = 'review'
        )
        SELECT
            (SELECT COUNT(*) FROM checkout_users) AS checkout_opened_users,
            COUNT(CASE WHEN status = 'paid' AND refund_requested_at IS NULL AND paid_at IS NOT NULL THEN 1 END) AS paid_total_orders,
            COUNT(DISTINCT CASE WHEN status = 'paid' AND refund_requested_at IS NULL AND paid_at IS NOT NULL THEN user_id END) AS paid_total_users,
            COUNT(DISTINCT CASE WHEN provider = 'stars' AND (
                checkout_shown_at IS NOT NULL OR invoice_sent_at IS NOT NULL
                OR payment_url != '' OR checkout_id != '' OR paid_at IS NOT NULL
            ) THEN user_id END) AS stars_checkout_users,
            COUNT(DISTINCT CASE WHEN provider = 'stars' AND (
                invoice_shown_at IS NOT NULL OR checkout_id != '' OR (status = 'paid' AND refund_requested_at IS NULL AND paid_at IS NOT NULL)
            ) THEN user_id END) AS stars_invoice_shown_users,
            COUNT(DISTINCT CASE WHEN provider = 'stars' AND (
                checkout_id != '' OR (status = 'paid' AND refund_requested_at IS NULL AND paid_at IS NOT NULL)
            ) THEN user_id END) AS stars_precheckout_users,
            COUNT(DISTINCT CASE WHEN provider = 'stars' AND status = 'paid' AND refund_requested_at IS NULL AND paid_at IS NOT NULL THEN user_id END) AS stars_paid_users,
            COUNT(CASE WHEN provider = 'stars' AND status = 'paid' AND refund_requested_at IS NULL AND paid_at IS NOT NULL THEN 1 END) AS stars_paid_orders,
            COALESCE(SUM(CASE WHEN provider = 'stars' AND status = 'paid' AND refund_requested_at IS NULL AND paid_at IS NOT NULL THEN amount_stars ELSE 0 END), 0) AS stars_sum,
            COUNT(CASE WHEN provider = 'stars' AND status IN ('expired', 'failed') THEN 1 END) AS stars_abandoned_orders,
            COALESCE(SUM(CASE WHEN provider = 'stars' AND status IN ('expired', 'failed') THEN amount_stars ELSE 0 END), 0) AS stars_abandoned_stars,
            COALESCE(SUM(CASE WHEN provider = 'stars' AND status IN ('expired', 'failed') THEN amount_rub ELSE 0 END), 0) AS stars_abandoned_rub,
            COUNT(DISTINCT CASE WHEN provider = 'stars' AND status IN ('expired', 'failed')
                AND NOT EXISTS (SELECT 1 FROM period_orders p2 WHERE p2.user_id = period_orders.user_id
                                AND p2.provider = 'stars' AND p2.status = 'paid' AND p2.refund_requested_at IS NULL)
                THEN user_id END) AS stars_abandoned_users
        FROM period_orders""",
        {'cutoff': cutoff},
    ) or {}
    ext_rows = await db.read(
        f"""WITH {period_orders_cte}
        SELECT provider,
               COUNT(DISTINCT CASE WHEN external_id != '' OR payment_url != '' OR invoice_sending_at IS NOT NULL
                   OR invoice_failure_at IS NOT NULL OR paid_at IS NOT NULL OR status = 'review' THEN user_id END) AS clicked_users,
               COUNT(DISTINCT CASE WHEN external_id != '' OR payment_url != ''
                   OR paid_at IS NOT NULL OR status = 'review' THEN user_id END) AS issued_users,
               COUNT(DISTINCT CASE WHEN invoice_rejected_at IS NOT NULL THEN user_id END) AS failed_creation_users,
               COUNT(DISTINCT CASE WHEN status = 'paid' AND refund_requested_at IS NULL AND paid_at IS NOT NULL THEN user_id END) AS paid_users,
               COUNT(CASE WHEN status = 'paid' AND refund_requested_at IS NULL AND paid_at IS NOT NULL THEN 1 END) AS paid_orders,
               COALESCE(SUM(CASE WHEN status = 'paid' AND refund_requested_at IS NULL AND paid_at IS NOT NULL THEN amount_rub ELSE 0 END), 0) AS rub_sum,
               COUNT(CASE WHEN status IN ('expired', 'failed') THEN 1 END) AS abandoned_orders,
               COALESCE(SUM(CASE WHEN status IN ('expired', 'failed') THEN amount_rub ELSE 0 END), 0) AS abandoned_rub,
               COUNT(DISTINCT CASE WHEN status IN ('expired', 'failed')
                   AND NOT EXISTS (SELECT 1 FROM period_orders p2 WHERE p2.user_id = period_orders.user_id
                                   AND p2.provider = period_orders.provider AND p2.status = 'paid' AND p2.refund_requested_at IS NULL)
                   THEN user_id END) AS abandoned_users
        FROM period_orders
        WHERE provider != 'stars'
        GROUP BY provider
        ORDER BY clicked_users DESC, paid_users DESC, provider ASC""",
        {'cutoff': cutoff},
        many=True,
    )
    external = []
    for row in ext_rows:
        clicked = int(row['clicked_users'] or 0)
        issued = int(row['issued_users'] or 0)
        external.append({
            'provider': row['provider'],
            'clicked_users': clicked,
            'issued_users': issued,
            'failed_creation_users': int(row['failed_creation_users'] or 0),
            'paid_users': int(row['paid_users'] or 0),
            'paid_orders': int(row['paid_orders'] or 0),
            'rub_sum': int(row['rub_sum'] or 0),
            'abandoned_users': int(row['abandoned_users'] or 0),
            'abandoned_orders': int(row['abandoned_orders'] or 0),
            'abandoned_rub': int(row['abandoned_rub'] or 0),
        })
    return {
        'checkout_opened_users': int(summary.get('checkout_opened_users') or 0),
        'paid_total_orders': int(summary.get('paid_total_orders') or 0),
        'paid_total_users': int(summary.get('paid_total_users') or 0),
        'stars': {
            'checkout_users': int(summary.get('stars_checkout_users') or 0),
            'invoice_shown_users': int(summary.get('stars_invoice_shown_users') or 0),
            'precheckout_users': int(summary.get('stars_precheckout_users') or 0),
            'paid_users': int(summary.get('stars_paid_users') or 0),
            'paid_orders': int(summary.get('stars_paid_orders') or 0),
            'stars_sum': int(summary.get('stars_sum') or 0),
            'abandoned_users': int(summary.get('stars_abandoned_users') or 0),
            'abandoned_orders': int(summary.get('stars_abandoned_orders') or 0),
            'abandoned_stars': int(summary.get('stars_abandoned_stars') or 0),
            'abandoned_rub': int(summary.get('stars_abandoned_rub') or 0),
        },
        'external': external,
    }


def via_greeting_sql(user_alias: str = 'u') -> str:
    """SQL predicate matching users whose initial arrival followed a delivered or started greeting."""
    return (
        f"EXISTS (SELECT 1 FROM greeting_events e WHERE e.user_id={user_alias}.user_id "
        f"AND (e.sent_at IS NOT NULL OR e.bot_started_at IS NOT NULL) "
        f"AND e.requested_at<=CAST(strftime('%s', COALESCE({user_alias}.first_start_at, {user_alias}.created_at)) AS INTEGER)+5)"
    )


async def audience_health_summary(db: Database, days: int | None = None, *, source: str = 'all') -> dict:
    """Summarize reachable vs blocked users, block sources, depth drop-off, and hot abandoners."""
    cutoff = report_cutoff(days)
    rates = await revenue_rates(db)
    net_expr = net_revenue_sql('o')
    blocked_expr = is_blocked_sql('u')
    via_expr = via_greeting_sql('u')
    where_parts = [non_test_user_sql('u')]
    params: dict = {**rates}
    if days is not None:
        where_parts.append('COALESCE(u.first_start_at, u.created_at) >= :cutoff')
        params['cutoff'] = cutoff
    if source == 'owner':
        where_parts.append("COALESCE(u.source_kind, '') != 'partner'")
    elif source == 'partner':
        where_parts.append("u.source_kind = 'partner'")
    where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ''

    base_cte = f"""WITH base AS (
        SELECT u.user_id,
               CASE WHEN {blocked_expr} THEN 1 ELSE 0 END AS blocked,
               COALESCE(u.bot_blocked_source, '') AS block_src,
               CASE WHEN COALESCE(u.bot_unblocked_at, '') != '' AND NOT {blocked_expr} THEN 1 ELSE 0 END AS unblocked,
               COALESCE(u.broadcast_opt_out, 0) AS opt_out,
               CASE WHEN COALESCE(u.is_premium, 0) != 0 THEN 1 ELSE 0 END AS is_premium,
               CASE WHEN {via_expr} THEN 1 ELSE 0 END AS via_greeting,
               CASE WHEN EXISTS (
                   SELECT 1 FROM orders o WHERE o.user_id=u.user_id
                     AND o.status='paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
               ) THEN 1 ELSE 0 END AS is_buyer,
               CASE WHEN EXISTS (
                   SELECT 1 FROM screen_views sv WHERE sv.user_id=u.user_id AND sv.screen_key='checkout'
               ) OR EXISTS (
                   SELECT 1 FROM orders o WHERE o.user_id=u.user_id
                     AND {commercial_order_sql('o')} AND o.status IN ('pending','expired','failed')
               ) THEN 1 ELSE 0 END AS reached_checkout,
               CASE WHEN EXISTS (
                   SELECT 1 FROM screen_views sv WHERE sv.user_id=u.user_id AND sv.screen_key='preview'
               ) THEN 1 ELSE 0 END AS saw_preview,
               CASE WHEN EXISTS (
                   SELECT 1 FROM screen_views sv WHERE sv.user_id=u.user_id AND sv.screen_key='tariff'
               ) THEN 1 ELSE 0 END AS saw_tariff,
               CASE WHEN EXISTS (
                   SELECT 1 FROM screen_views sv WHERE sv.user_id=u.user_id AND sv.screen_key='catalog'
               ) THEN 1 ELSE 0 END AS saw_catalog
        FROM users u
        {where_sql}
    )"""
    row = await db.read(
        f"""{base_cte}
        SELECT
            COUNT(*) AS total,
            COALESCE(SUM(CASE WHEN blocked = 0 THEN 1 ELSE 0 END), 0) AS reachable,
            COALESCE(SUM(blocked), 0) AS blocked,
            COALESCE(SUM(CASE WHEN blocked = 1 AND block_src = 'my_chat_member' THEN 1 ELSE 0 END), 0) AS blocked_telegram,
            COALESCE(SUM(CASE WHEN blocked = 1 AND block_src = 'broadcast_error' THEN 1 ELSE 0 END), 0) AS blocked_broadcast,
            COALESCE(SUM(CASE WHEN blocked = 1 AND block_src NOT IN ('my_chat_member', 'broadcast_error') THEN 1 ELSE 0 END), 0) AS blocked_push,
            COALESCE(SUM(unblocked), 0) AS unblocked_count,
            COALESCE(SUM(opt_out), 0) AS opt_out,
            COALESCE(SUM(is_premium), 0) AS premium,
            COALESCE(SUM(CASE WHEN is_premium = 1 AND blocked = 1 THEN 1 ELSE 0 END), 0) AS premium_blocked,
            COALESCE(SUM(is_buyer), 0) AS buyers,
            COALESCE(SUM(CASE WHEN is_buyer = 1 AND blocked = 1 THEN 1 ELSE 0 END), 0) AS buyers_blocked,
            COALESCE(SUM(CASE WHEN is_buyer = 0 AND blocked = 0 THEN 1 ELSE 0 END), 0) AS never_bought_reachable,
            COALESCE(SUM(CASE WHEN is_buyer = 0 AND reached_checkout = 1 AND blocked = 0 THEN 1 ELSE 0 END), 0) AS abandoners_reachable,
            COALESCE(SUM(CASE WHEN via_greeting = 1 THEN 1 ELSE 0 END), 0) AS greeting_total,
            COALESCE(SUM(CASE WHEN via_greeting = 1 AND blocked = 1 THEN 1 ELSE 0 END), 0) AS greeting_blocked,
            COALESCE(SUM(CASE WHEN via_greeting = 0 THEN 1 ELSE 0 END), 0) AS direct_total,
            COALESCE(SUM(CASE WHEN via_greeting = 0 AND blocked = 1 THEN 1 ELSE 0 END), 0) AS direct_blocked,
            COALESCE((
                SELECT SUM(max_rub) FROM (
                    SELECT o.user_id,
                           MAX(CASE WHEN o.provider='stars'
                                    THEN ROUND(o.amount_stars * :star_usd * :usd_rub, 2)
                                    ELSE {net_expr} END) AS max_rub
                    FROM orders o JOIN base b ON b.user_id=o.user_id
                    WHERE {commercial_order_sql('o')} AND o.status IN ('pending','expired','failed')
                      AND b.blocked = 0 AND b.is_buyer = 0
                    GROUP BY o.user_id
                )
            ), 0) AS abandoners_rub
        FROM base""",
        params,
    ) or {}
    depth_rows = await db.read(
        f"""{base_cte},
        staged AS (
            SELECT
                CASE
                    WHEN is_buyer = 1 THEN 'buyer'
                    WHEN reached_checkout = 1 THEN 'checkout'
                    WHEN saw_preview = 1 THEN 'preview'
                    WHEN saw_tariff = 1 THEN 'tariff'
                    WHEN saw_catalog = 1 THEN 'catalog'
                    ELSE 'no_screens'
                END AS stage,
                blocked
            FROM base
        )
        SELECT stage, COUNT(*) AS total, COALESCE(SUM(blocked), 0) AS blocked
        FROM staged GROUP BY stage""",
        params,
        many=True,
    )
    depth = {key: {'total': 0, 'blocked': 0} for key in ('no_screens', 'catalog', 'tariff', 'preview', 'checkout', 'buyer')}
    for item in depth_rows:
        depth[item['stage']] = {'total': int(item['total'] or 0), 'blocked': int(item['blocked'] or 0)}
    return {
        'total': int(row.get('total') or 0),
        'reachable': int(row.get('reachable') or 0),
        'blocked': int(row.get('blocked') or 0),
        'blocked_telegram': int(row.get('blocked_telegram') or 0),
        'blocked_broadcast': int(row.get('blocked_broadcast') or 0),
        'blocked_push': int(row.get('blocked_push') or 0),
        'unblocked_count': int(row.get('unblocked_count') or 0),
        'opt_out': int(row.get('opt_out') or 0),
        'premium': int(row.get('premium') or 0),
        'premium_blocked': int(row.get('premium_blocked') or 0),
        'buyers': int(row.get('buyers') or 0),
        'buyers_blocked': int(row.get('buyers_blocked') or 0),
        'never_bought_reachable': int(row.get('never_bought_reachable') or 0),
        'abandoners_reachable': int(row.get('abandoners_reachable') or 0),
        'abandoners_rub': int(round(float(row.get('abandoners_rub') or 0))),
        'greeting_total': int(row.get('greeting_total') or 0),
        'greeting_blocked': int(row.get('greeting_blocked') or 0),
        'direct_total': int(row.get('direct_total') or 0),
        'direct_blocked': int(row.get('direct_blocked') or 0),
        'depth': depth,
    }


async def users_origin_summary(db: Database) -> dict[str, int]:
    """Return total user count split into greeting-acquired, direct bot launch, and paying whales."""
    via_sql = via_greeting_sql('u')
    row = await db.read(
        f"""SELECT
            COUNT(*) AS total,
            COALESCE(SUM(CASE WHEN {via_sql} THEN 1 ELSE 0 END), 0) AS from_greetings,
            (SELECT COUNT(*) FROM (
                SELECT o.user_id FROM users u
                JOIN orders o ON o.user_id=u.user_id
                WHERE o.status='paid' AND {commercial_order_sql('o')} AND {non_test_user_sql('u')} AND o.refund_requested_at IS NULL
                GROUP BY o.user_id
                HAVING COALESCE(SUM(o.amount_rub), 0) > 0
            )) AS whales
        FROM users u WHERE {non_test_user_sql('u')}"""
    ) or {}
    total = int(row.get('total') or 0)
    from_greetings = int(row.get('from_greetings') or 0)
    return {
        'total': total,
        'from_greetings': from_greetings,
        'direct': total - from_greetings,
        'whales': int(row.get('whales') or 0),
    }


TIME_BUCKETS = ('<1m', '1-5m', '5-30m', '30m-24h', '>24h')


def _bucket_sql(end_expr: str, start_expr: str) -> str:
    diff = f"(strftime('%s', {end_expr}) - strftime('%s', {start_expr}))"
    return (
        f"CASE WHEN {diff} < 60 THEN '<1m' "
        f"WHEN {diff} < 300 THEN '1-5m' "
        f"WHEN {diff} < 1800 THEN '5-30m' "
        f"WHEN {diff} < 86400 THEN '30m-24h' "
        f"ELSE '>24h' END"
    )


async def cohort_behavior_summary(db: Database, days: int | None, *, source: str = 'all') -> dict:
    """Return deep cohort behavior across buyers, abandoners, stayers, and blocked users."""
    cutoff = report_cutoff(days)
    blocked_expr = is_blocked_sql('u')
    via_expr = via_greeting_sql('u')
    where_parts = [non_test_user_sql('u')]
    params: dict = {}
    if days is not None:
        where_parts.append('COALESCE(u.first_start_at, u.created_at) >= :cutoff')
        params['cutoff'] = cutoff
    if source == 'owner':
        where_parts.append("COALESCE(u.source_kind, '') != 'partner'")
    elif source == 'partner':
        where_parts.append("u.source_kind = 'partner'")
    where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ''

    base_cte = f"""WITH u_seg AS (
        SELECT u.user_id,
               COALESCE(u.is_premium, 0) AS prem,
               COALESCE(u.first_start_at, u.created_at) AS start_at,
               COALESCE(u.last_seen, u.first_start_at, u.created_at) AS last_seen,
               NULLIF(u.bot_blocked_at, '') AS bot_blocked_at,
               CASE WHEN {blocked_expr} THEN 1 ELSE 0 END AS blocked,
               CASE WHEN {via_expr} THEN 0 ELSE 1 END AS is_direct,
               CASE WHEN EXISTS (
                   SELECT 1 FROM orders o WHERE o.user_id=u.user_id
                     AND o.status='paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
               ) THEN 1 ELSE 0 END AS is_buyer,
               CASE WHEN EXISTS (
                   SELECT 1 FROM orders o WHERE o.user_id=u.user_id
                     AND {commercial_order_sql('o')} AND o.status IN ('pending','expired','failed')
               ) THEN 1 ELSE 0 END AS has_unpaid,
               (SELECT MIN(o.paid_at) FROM orders o WHERE o.user_id=u.user_id
                  AND o.status='paid' AND {commercial_order_sql('o')} AND o.refund_requested_at IS NULL
                  AND o.paid_at IS NOT NULL) AS first_paid_at
        FROM users u
        {where_sql}
    ),
    seg AS (
        SELECT *,
               CASE
                   WHEN is_buyer=1 THEN 'buyer'
                   WHEN blocked=1 THEN 'blocked'
                   WHEN has_unpaid=1 THEN 'abandoner_alive'
                   ELSE 'stayer_alive'
               END AS segment
        FROM u_seg
    )"""

    seg_rows, last_rows, buyer_t_rows, block_t_rows, block_exact_rows, stay_t_rows, switch_rows = await asyncio.gather(
        db.read(
            f"""{base_cte}
            SELECT segment,
                   COUNT(*) AS users,
                   COALESCE(SUM(prem), 0) AS prem,
                   COALESCE(SUM(is_direct), 0) AS direct_users,
                   COALESCE(AVG(CASE WHEN last_seen>=start_at
                       THEN (strftime('%s', last_seen) - strftime('%s', start_at)) / 60.0 END), 0) AS avg_active_mins,
                   COALESCE(AVG((SELECT COALESCE(SUM(sv.views_count), 0)
                                 FROM screen_views sv WHERE sv.user_id=seg.user_id)), 0) AS avg_clicks,
                   COALESCE(AVG((SELECT COUNT(DISTINCT sv.tariff_id)
                                 FROM screen_views sv
                                 WHERE sv.user_id=seg.user_id AND sv.screen_key='tariff' AND sv.tariff_id>0)), 0) AS avg_tariffs,
                   COUNT(CASE WHEN EXISTS (SELECT 1 FROM screen_views sv
                       WHERE sv.user_id=seg.user_id AND sv.screen_key='preview') THEN 1 END) AS saw_preview,
                   COUNT(CASE WHEN EXISTS (SELECT 1 FROM screen_views sv
                       WHERE sv.user_id=seg.user_id AND sv.screen_key='reviews') THEN 1 END) AS saw_reviews,
                   COUNT(CASE WHEN EXISTS (SELECT 1 FROM screen_views sv
                       WHERE sv.user_id=seg.user_id AND sv.screen_key='checkout') THEN 1 END) AS saw_checkout,
                   COUNT(CASE WHEN EXISTS (SELECT 1 FROM screen_views sv
                       WHERE sv.user_id=seg.user_id AND sv.screen_key='info') THEN 1 END) AS saw_info,
                   COUNT(CASE WHEN EXISTS (SELECT 1 FROM screen_views sv
                       WHERE sv.user_id=seg.user_id AND sv.screen_key='help') THEN 1 END) AS saw_help
            FROM seg GROUP BY segment""",
            params,
            many=True,
        ),
        db.read(
            f"""{base_cte},
            last_sv AS (
                SELECT user_id, screen_key,
                       ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY last_viewed_at DESC, views_count DESC) AS rn
                FROM screen_views
            )
            SELECT seg.segment, COALESCE(l.screen_key, 'none') AS screen_key, COUNT(*) AS users
            FROM seg LEFT JOIN last_sv l ON l.user_id=seg.user_id AND l.rn=1
            WHERE seg.segment IN ('blocked', 'stayer_alive', 'abandoner_alive')
            GROUP BY seg.segment, screen_key
            ORDER BY seg.segment, users DESC, screen_key ASC""",
            params,
            many=True,
        ),
        db.read(
            f"""{base_cte}
            SELECT {_bucket_sql('first_paid_at', 'start_at')} AS bucket, COUNT(*) AS users
            FROM seg WHERE is_buyer=1 AND first_paid_at IS NOT NULL
            GROUP BY bucket""",
            params,
            many=True,
        ),
        db.read(
            f"""{base_cte}
            SELECT {_bucket_sql('last_seen', 'start_at')} AS bucket, COUNT(*) AS users
            FROM seg WHERE segment='blocked'
            GROUP BY bucket""",
            params,
            many=True,
        ),
        db.read(
            f"""{base_cte}
            SELECT {_bucket_sql('bot_blocked_at', 'start_at')} AS bucket, COUNT(*) AS users
            FROM seg WHERE segment='blocked' AND bot_blocked_at IS NOT NULL
            GROUP BY bucket""",
            params,
            many=True,
        ),
        db.read(
            f"""{base_cte}
            SELECT {_bucket_sql('last_seen', 'start_at')} AS bucket, COUNT(*) AS users
            FROM seg WHERE segment='stayer_alive'
            GROUP BY bucket""",
            params,
            many=True,
        ),
        db.read(
            f"""{base_cte},
            ord_prov AS (
                SELECT o.user_id,
                       COUNT(DISTINCT o.provider) AS prov_cnt,
                       MAX(CASE WHEN o.status='paid' AND o.refund_requested_at IS NULL THEN 1 ELSE 0 END) AS bought
                FROM orders o JOIN seg ON seg.user_id=o.user_id
                WHERE {commercial_order_sql('o')}
                GROUP BY o.user_id
            )
            SELECT CASE WHEN prov_cnt >= 2 THEN 'multi' ELSE 'single' END AS grp,
                   COUNT(*) AS users,
                   COALESCE(SUM(bought), 0) AS buyers
            FROM ord_prov GROUP BY grp""",
            params,
            many=True,
        ),
    )

    seg_keys = ('buyer', 'abandoner_alive', 'stayer_alive', 'blocked')
    segments = {
        k: {
            'users': 0, 'prem': 0, 'direct_users': 0, 'avg_active_mins': 0.0,
            'avg_clicks': 0.0, 'avg_tariffs': 0.0,
            'saw_preview': 0, 'saw_reviews': 0, 'saw_checkout': 0, 'saw_info': 0, 'saw_help': 0,
        }
        for k in seg_keys
    }
    for r in seg_rows:
        k = r['segment']
        if k in segments:
            segments[k] = {
                'users': int(r['users'] or 0),
                'prem': int(r['prem'] or 0),
                'direct_users': int(r['direct_users'] or 0),
                'avg_active_mins': round(float(r['avg_active_mins'] or 0.0), 1),
                'avg_clicks': round(float(r['avg_clicks'] or 0.0), 1),
                'avg_tariffs': round(float(r['avg_tariffs'] or 0.0), 2),
                'saw_preview': int(r['saw_preview'] or 0),
                'saw_reviews': int(r['saw_reviews'] or 0),
                'saw_checkout': int(r['saw_checkout'] or 0),
                'saw_info': int(r['saw_info'] or 0),
                'saw_help': int(r['saw_help'] or 0),
            }

    last_screen: dict[str, list[tuple[str, int]]] = {
        'blocked': [], 'stayer_alive': [], 'abandoner_alive': [],
    }
    for r in last_rows:
        last_screen.setdefault(r['segment'], []).append((str(r['screen_key']), int(r['users'] or 0)))

    def _buckets(rows: list[dict]) -> dict[str, int]:
        out = dict.fromkeys(TIME_BUCKETS, 0)
        for r in rows:
            b = r['bucket']
            if b in out:
                out[b] = int(r['users'] or 0)
        return out

    buyer_time = _buckets(buyer_t_rows)
    blocked_active = _buckets(block_t_rows)
    blocked_exact = _buckets(block_exact_rows)
    stayer_active = _buckets(stay_t_rows)

    sw_map = {r['grp']: (int(r['users'] or 0), int(r['buyers'] or 0)) for r in switch_rows}
    single_u, single_b = sw_map.get('single', (0, 0))
    multi_u, multi_b = sw_map.get('multi', (0, 0))

    total = sum(s['users'] for s in segments.values())
    direct_u = sum(s['direct_users'] for s in segments.values())
    prem_u = sum(s['prem'] for s in segments.values())
    buyers = segments['buyer']['users']
    checkout_u = sum(s['saw_checkout'] for s in segments.values())
    direct_pct = round(direct_u / total * 100, 1) if total else 0.0
    prem_pct = round(prem_u / total * 100, 1) if total else 0.0
    checkout_pct = round(checkout_u / total * 100, 1) if total else 0.0
    cr_pct = round(buyers / total * 100, 2) if total else 0.0

    if total < 15:
        q_label = '⏳ Мало данных'
    elif cr_pct >= 3.0 or (prem_pct >= 15.0 and direct_pct >= 50.0):
        q_label = '🔥 Горячий'
    elif prem_pct < 8.0 and cr_pct < 1.5:
        q_label = '🧊 Холодный'
    else:
        q_label = '🟡 Средний'

    return {
        'total': total,
        'segments': segments,
        'last_screen': last_screen,
        'buyer_time': buyer_time,
        'blocked_active': blocked_active,
        'blocked_exact': blocked_exact,
        'blocked_exact_total': sum(blocked_exact.values()),
        'stayer_active': stayer_active,
        'provider_switching': {
            'single_users': single_u, 'single_buyers': single_b,
            'multi_users': multi_u, 'multi_buyers': multi_b,
        },
        'traffic_quality': {
            'label': q_label,
            'total': total,
            'direct_users': direct_u, 'direct_pct': direct_pct,
            'prem_users': prem_u, 'prem_pct': prem_pct,
            'checkout_users': checkout_u, 'checkout_pct': checkout_pct,
            'buyers': buyers, 'cr_pct': cr_pct,
        },
    }
